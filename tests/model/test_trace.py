import pytest

from netlab_sim._base.core import Environment
from netlab_sim._model import flows
from netlab_sim._model import forwarding as fw
from netlab_sim._model.addressing import AddressFamily, to_int
from netlab_sim._model.igp import oracle_igp
from netlab_sim._model.network import Network
from netlab_sim._model.packets import PacketTemplate
from netlab_sim._runtime.simulation import Simulation
from tests.model.test_network import build_diamond


def A(text):
    return to_int(text)[0]


def probe(dst='10.0.0.4', sport=49152, **kw):
    return PacketTemplate(
        AddressFamily.IPV4, A('10.0.0.1'), A(dst), sport=sport, **kw
    ).to_packet()


class TestTrace:
    def test_probe_reaches_r4_with_ttl_accounting(self):
        net, R = build_diamond()
        net.converge()
        t = net.trace('R1', probe())
        assert (
            t.outcome == fw.DELIVER
            and t.path[0] == 'R1'
            and t.path[-1] == 'R4'
            and len(t.hops) == 3
        )
        transit = t.hops[1]
        assert t.hops[0].packet.ttl == 64  # originated: no decrement at the source
        assert (
            transit.packet.ttl == 63 and t.hops[2].packet.ttl == 63
        )  # transit decrements once; delivery does not
        assert t.hops[0].edge_id is not None
        # Both ECMP branches are used by different flows.
        paths = {net.trace('R1', probe(sport=49152 + i)).path[1] for i in range(64)}
        assert paths == {'R2', 'R3'}
        # LAG member selection spreads flows across both members when going via R2.
        members = {
            h.member
            for i in range(64)
            for h in net.trace('R1', probe(sport=49152 + i)).hops
            if h.device == 'R1' and h.egress == 'Po1'
        }
        assert members == {'eth1', 'eth2'}

    def test_ttl_expiry_and_no_route(self):
        net, R = build_diamond()
        net.converge()
        t = net.trace('R1', probe(ttl=1))
        assert (
            t.outcome == fw.DROP
            and t.reason == fw.TTL_EXPIRED
            and t.path == ('R1', t.path[1])
        )
        t2 = net.trace('R1', probe(dst='10.9.9.9'))
        assert (t2.outcome, t2.reason) == (fw.DROP, fw.NO_ROUTE)

    def test_stale_routing_over_a_failed_link_drops_at_transmission(self):
        net, R = build_diamond(min_links=1)
        net.converge()
        # Fail the R1-R3 link but do not converge: the FIB still points at eth3.
        net.links['R1:eth3--R3:eth1'].fail()
        results = {net.trace('R1', probe(sport=49152 + i)).reason for i in range(32)}
        assert fw.LINK_DOWN in results
        net.converge()
        assert all(
            net.trace('R1', probe(sport=49152 + i)).outcome == fw.DELIVER
            for i in range(32)
        )

    def test_mac_mismatch_and_loop(self):
        net, R = build_diamond()
        net.add_source(oracle_igp)
        net.converge()
        from netlab_sim._model.packets import ETHERTYPE_IPV4, EthernetFrame

        view = net.view('R3')
        frame = EthernetFrame(0x1234, 0x5678, ETHERTYPE_IPV4, probe())
        assert fw.receive_frame(view, 'eth1', frame).reason == fw.MAC_MISMATCH
        # A mutual static pair is a forwarding loop: the probe expires.
        R['R2'].add_route('10.9.0.0/16', [('Po1', '10.1.12.0')])
        R['R1'].add_route('10.9.0.0/16', [('Po1', '10.1.12.1')])
        net.converge()
        t = net.trace('R1', probe(dst='10.9.9.9', ttl=8))
        assert (t.outcome, t.reason) == (fw.DROP, fw.TTL_EXPIRED) and len(
            t.hops
        ) == 9  # originator + 8 transit steps


def chain(count, ttl):
    """r000 - r001 - ..., and a packet from the first router to the last."""
    net = Network()
    devices = [net.add_device(f'r{i:03}') for i in range(count)]
    for i, device in enumerate(devices, 1):
        device.add_loopback('lo', ipv4=[f'10.0.0.{i}/32'])
    for near, far in zip(devices, devices[1:], strict=False):
        net.add_p2p(near, 'e', far, 'w', unnumbered=True)
    net.add_source(oracle_igp)
    net.converge()
    template = PacketTemplate(4, A('10.0.0.1'), A(f'10.0.0.{count}'), ttl=ttl)
    return net, template


@pytest.mark.parametrize(
    ('count', 'ttl', 'outcome', 'reason'),
    [
        # 63 transit routers take a TTL of 64 down to 1.
        (65, 64, fw.DELIVER, None),
        (66, 64, fw.DROP, fw.TTL_EXPIRED),
        (70, 255, fw.DELIVER, None),
    ],
)
def test_only_its_ttl_limits_the_path_of_a_packet(count, ttl, outcome, reason):
    net, template = chain(count, ttl)
    last = f'r{count - 1 if reason is None else 64:03}'
    walk = net.trace('r000', template.to_packet())
    assert (walk.outcome, walk.reason, walk.path[-1]) == (outcome, reason, last)
    env = Environment()
    sim = Simulation(env, net)
    process = sim.send('r000', template.to_packet())
    env.run()
    assert process.value == walk
    dst = f'10.0.0.{count}'
    net.add_demand('d', 'r000', dst, 100, mode=flows.HASH, template=template)
    net.converge()
    drops = {} if reason is None else {reason: 100}
    assert dict(net.placement.dropped_by_reason) == drops
