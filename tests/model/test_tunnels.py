"""Strict tunnels that a controller installs: groups of segment lists, the
choice of a group by class, repair at the head and binding SIDs."""

import pytest

from netlab_sim._base.core import Environment
from netlab_sim._model import flows
from netlab_sim._model import forwarding as fw
from netlab_sim._model import srv6 as sr
from netlab_sim._model.addressing import to_network
from netlab_sim._model.contracts import STATIC
from netlab_sim._model.igp import oracle_igp
from netlab_sim._model.network import Network
from netlab_sim._model.routing import Nexthop
from netlab_sim._runtime import Simulation

GOLD, BULK = 100, 200


def backbone(names, links, **config):
    """Routers with one persistent uA for each port and a uDT46."""
    net = Network(q=1)
    dev = {n: net.add_device(n, **config) for n in names}
    for i, n in enumerate(names, 1):
        dev[n].add_loopback('lo', ipv4=(f'10.0.0.{i}/32',))
        dev[n].add_loopback('lo2', ipv6=(f'2001:db8::{i}/128',))
    for a, b, metric in links:
        ends = [
            dev[x].add_ethernet(
                y,
                speed=1000,
                unnumbered=True,
                metric=metric,
                carrier_delay_down=0.020,
                carrier_delay_up=0,
                forwarding_v6=True,
            )
            for x, y in ((a, b), (b, a))
        ]
        net.add_link(*ends, capacity=1000)
    for i, n in enumerate(names, 1):
        dev[n].add_locator('sr', structure=sr.F3216_GIB, node_id=i)
        dev[n].add_local_sid(sr.END_DT46, structure=sr.F3216_TERMINAL)
        for a, b, _ in links:
            if n in (a, b):
                dev[n].add_local_sid(
                    sr.END_X,
                    interface=b if n == a else a,
                    structure=sr.F3216_LIB,
                    flavors=sr.NEXT_CSID,
                    persistent=True,
                )
    net.add_source(oracle_igp)
    return net, dev


def along(*nodes, weight=1, more=()):
    lines = tuple(sr.AdjSeg(a, b) for a, b in zip(nodes, nodes[1:], strict=False))
    return sr.SegmentList((*lines, *(more or (sr.TermSeg(nodes[-1]),))), weight)


def tail(net, node):
    return net.state.devices[node].interfaces['lo2'].config.ipv6[0][0]


def group(net, color, node, *lists):
    return sr.SrPolicy(
        STATIC,
        color,
        tail(net, node),
        candidate_paths=(sr.CandidatePath(segment_lists=lists),),
        fallback=sr.FALLBACK_DROP,
        validate=False,
    )


SQUARE = (
    ('R', 'P', 'Q', 'E'),
    (('R', 'P', 1), ('R', 'Q', 1), ('P', 'E', 1), ('Q', 'E', 5)),
)


def cut(net, a, b):
    for link in net.links.values():
        if {device for device, _ in link.endpoints} == {a, b}:
            link.fail()


def directions(net):
    names = {}
    for link in net.links.values():
        for (a, _), (b, _) in (link.endpoints, link.endpoints[::-1]):
            names[link.edge(a)] = f'{a}>{b}'
    return names


def edges(net, demand):
    """Units of one demand on each direction."""
    names = directions(net)
    return {names[edge]: units for edge, units in net.placement.demands[demand].edges}


def lost(net):
    """Units lost on each direction, with the reason."""
    names, out = directions(net), {}
    for demand in net.placement.demands.values():
        for reason, where, units in demand.drops:
            key = reason, names[flows.edge_of_location(where)]
            out[key] = out.get(key, 0) + units
    return out


def two_tunnels(**config):
    net, dev = backbone(*SQUARE, **config)
    dev['E'].add_loopback('svc', ipv4=('10.9.0.1/32',))
    group_of_two = group(net, GOLD, 'E', along('R', 'P', 'E'), along('R', 'Q', 'E'))
    dev['R'].policy_client().add(group_of_two)
    steer = sr.PolicyByClass(tail(net, 'E'), ((1, GOLD), (2, BULK)))
    dev['R'].add_route('10.9.0.1/32', [Nexthop(policy=steer)])
    net.add_demand('gold', 'R', '10.9.0.1', 40, dscp=1)
    return net, dev


def test_a_group_shrinks_in_one_step():
    net, dev = two_tunnels()
    net.converge()
    assert edges(net, 'gold') == {'R>P': 20, 'P>E': 20, 'R>Q': 20, 'Q>E': 20}
    dev['R'].policy_client().replace(group(net, GOLD, 'E', along('R', 'Q', 'E')))
    net.converge()
    assert edges(net, 'gold') == {'R>Q': 40, 'Q>E': 40}


def test_sync_replaces_every_group_of_the_client_at_the_same_instant():
    net, dev = two_tunnels(fib_update_time=0.050)
    bulk = group(net, BULK, 'E', along('R', 'Q', 'E'))
    dev['R'].policy_client().add(bulk)
    net.add_demand('bulk', 'R', '10.9.0.1', 10, dscp=2)
    sim = Simulation(Environment(), net)
    dev['R'].policy_client().sync(
        [
            group(net, GOLD, 'E', along('R', 'Q', 'E')),
            group(net, BULK, 'E', along('R', 'P', 'E')),
        ]
    )
    sim.run_until(0.049)
    assert edges(net, 'gold')['R>P'] == 20 and edges(net, 'bulk') == {
        'R>Q': 10,
        'Q>E': 10,
    }
    sim.run_until(0.051)
    assert edges(net, 'gold') == {'R>Q': 40, 'Q>E': 40}
    assert edges(net, 'bulk') == {'R>P': 10, 'P>E': 10}
    dev['R'].policy_client().sync([group(net, GOLD, 'E', along('R', 'P', 'E'))])
    assert {key[0] for key in dev['R'].node.srv6_policies.policies} == {GOLD}


@pytest.mark.parametrize('mode', [flows.FLUID, flows.HASH])
def test_the_class_picks_a_group_only_after_the_route(mode):
    net, dev = two_tunnels()
    dev['R'].policy_client().add(group(net, BULK, 'E', along('R', 'Q', 'E')))
    # The same class to an address that is not reached through the groups.
    net.add_demand('plain', 'R', '10.0.0.4', 10, dscp=2, mode=mode)
    net.add_demand('bulk', 'R', '10.9.0.1', 10, dscp=2, mode=mode)
    net.add_demand('other', 'R', '10.9.0.1', 10, dscp=3, mode=mode)
    net.converge()
    assert edges(net, 'plain') == {'R>P': 10, 'P>E': 10}
    assert edges(net, 'bulk') == {'R>Q': 10, 'Q>E': 10}
    assert dict(net.placement.dropped_by_reason) == {fw.POLICY_DOWN: 10}
    seen = net.placement.demands['bulk'].policies
    assert [(p.device, p.color, p.delivered) for p in seen] == [('R', BULK, 10)]


@pytest.mark.parametrize('compiled', [True, False], ids=['route', 'class'])
@pytest.mark.parametrize('repair', [True, False])
def test_local_repair_leaves_out_a_tunnel_whose_first_link_is_down(repair, compiled):
    net, dev = two_tunnels(local_repair=repair, fib_update_time=1)
    if compiled:
        ref = sr.PolicyRef(GOLD, tail(net, 'E'))
        dev['R'].add_route('10.9.0.1/32', [Nexthop(policy=ref)])
    sim = Simulation(Environment(), net)
    cut(net, 'R', 'P')
    missing = {}
    for at in (0.019, 0.021):
        sim.run_until(at)
        missing[at] = 40 - net.placement.delivered_total
    assert missing == {0.019: 20, 0.021: 0 if repair else 20}


def test_a_group_without_a_live_first_link_loses_its_traffic_on_the_port():
    net, dev = two_tunnels(local_repair=True, fib_update_time=0.050)
    sim = Simulation(Environment(), net)
    cut(net, 'R', 'P')
    cut(net, 'R', 'Q')
    sim.run_until(1)
    assert net.placement.delivered_total == 0
    assert lost(net) == {(fw.EGRESS_DOWN, 'R>P'): 20, (fw.EGRESS_DOWN, 'R>Q'): 20}


def test_the_head_does_not_notice_a_failure_further_on():
    net, dev = two_tunnels(local_repair=True, fib_update_time=0.050)
    sim = Simulation(Environment(), net)
    installed = dev['R'].fib(6).policy_programs
    cut(net, 'P', 'E')
    sim.run_until(10)
    assert dev['R'].fib(6).policy_programs == installed
    assert net.placement.delivered_total == 20
    # The uA stays, so the loss is on the port even after P has a new table.
    assert lost(net) == {(fw.EGRESS_DOWN, 'P>E'): 20}


def test_tunnels_of_one_demand_share_a_link_evenly():
    """Two tunnels bring 16 each to a link of 24, and each gets 12 over it. One of
    them then crosses a link that has room for 10."""
    names = ('R', 'P', 'Q', 'E')
    links = (('R', 'P', 1), ('P', 'E', 1), ('P', 'Q', 1), ('Q', 'E', 1))
    net, dev = backbone(names, links)
    room = {('P', 'R'): 24, ('E', 'P'): 10}
    for link in net.links.values():
        ends = tuple(sorted(device for device, _ in link.endpoints))
        link.configure(capacity=room.get(ends, 1000))
    dev['E'].add_loopback('svc', ipv4=('10.9.0.1/32',))
    both = along('R', 'P', 'E'), along('R', 'P', 'Q', 'E')
    dev['R'].policy_client().add(group(net, GOLD, 'E', *both))
    ref = sr.PolicyRef(GOLD, tail(net, 'E'))
    dev['R'].add_route('10.9.0.1/32', [Nexthop(policy=ref)])
    net.add_demand('gold', 'R', '10.9.0.1', 32)
    net.converge()
    assert edges(net, 'gold') == {'R>P': 32, 'P>E': 12, 'P>Q': 12, 'Q>E': 12}
    assert lost(net) == {(fw.CONGESTION, 'R>P'): 8, (fw.CONGESTION, 'P>E'): 2}


def test_decapsulated_traffic_is_lost_on_the_link_like_any_other():
    names, links = SQUARE
    net, dev = backbone((*names, 'X'), (*links, ('E', 'X', 1)), fib_update_time=0.050)
    dev['X'].add_loopback('svc', ipv4=('10.9.0.1/32',))
    dev['R'].policy_client().add(group(net, GOLD, 'E', along('R', 'P', 'E')))
    ref = sr.PolicyRef(GOLD, tail(net, 'E'))
    dev['R'].add_route('10.9.0.1/32', [Nexthop(policy=ref)])
    dev['E'].add_route('10.9.0.1/32', [Nexthop(interface='X')])
    net.add_demand('in the tunnel', 'R', '10.9.0.1', 40)
    net.add_demand('plain', 'E', '10.9.0.1', 10)
    sim = Simulation(Environment(), net)
    cut(net, 'E', 'X')
    sim.run_until(0.021)  # The port is known to be down, the table is still old.
    assert lost(net) == {(fw.EGRESS_DOWN, 'E>X'): 50}


def test_a_remote_change_starts_no_installation_at_the_head():
    """A later change must get its own full installation time."""
    net, dev = two_tunnels(local_repair=True, fib_update_time=0.050)
    sim = Simulation(Environment(), net)
    epoch = dict(dev['R'].node.resolver_input_epoch.items())
    cut(net, 'P', 'E')
    sim.run_until(0.010)  # nobody has noticed yet
    assert dict(dev['R'].node.resolver_input_epoch.items()) == epoch


def test_a_port_without_routes_opens_no_window_because_of_a_group():
    net, dev = two_tunnels(local_repair=True, fib_update_time=0.050)
    other = net.add_device('X')
    ends = [
        d.add_ethernet(name, speed=1, unnumbered=True, igp=False, carrier_delay_down=0)
        for d, name in ((dev['R'], 'X'), (other, 'R'))
    ]
    net.add_link(*ends, capacity=1)
    sim = Simulation(Environment(), net)
    epoch = dict(dev['R'].node.resolver_input_epoch.items())
    cut(net, 'R', 'X')
    sim.run_until(1)
    assert dict(dev['R'].node.resolver_input_epoch.items()) == epoch


CHAIN = [f'n{i}' for i in range(10)]


def chain():
    links = [(a, b, 1) for a, b in zip(CHAIN, CHAIN[1:], strict=False)]
    net, dev = backbone(CHAIN, links)
    end = CHAIN[-1]
    dev['n6'].policy_client().add(group(net, 7, end, along(*CHAIN[6:])))
    binding = dev['n6'].add_local_sid(
        sr.END_B6_ENCAPS_RED,
        structure=sr.F3216_LIB,
        flavors=sr.NEXT_CSID,
        policy=(7, tail(net, end)),
    )
    more = (
        sr.LiteralSid(binding.sid, binding.structure, binding.flavors),
        sr.TermSeg(end),
    )
    dev['n0'].policy_client().add(group(net, GOLD, end, along(*CHAIN[:7], more=more)))
    dev[end].add_loopback('svc', ipv4=('10.9.0.1/32',))
    steer = sr.PolicyByClass(tail(net, end), ((1, GOLD),))
    dev['n0'].add_route('10.9.0.1/32', [Nexthop(policy=steer)])
    net.add_demand('d', 'n0', '10.9.0.1', 40, dscp=1)
    return net, dev


def test_a_binding_sid_continues_a_long_path():
    """RFC 8986 section 4.14: the received packet gets a second outer header."""
    net, dev = chain()
    net.converge()
    assert net.placement.delivered_total == 40
    assert edges(net, 'd') == {
        f'{a}>{b}': 40 for a, b in zip(CHAIN, CHAIN[1:], strict=False)
    }
    dev['n6'].policy_client().delete((7, tail(net, CHAIN[-1])))
    net.converge()
    assert dict(net.placement.dropped_by_reason) == {fw.POLICY_DOWN: 40}


def test_a_binding_sid_names_its_policy_and_nothing_else_does():
    _, dev = backbone(*SQUARE)
    with pytest.raises(ValueError, match='names a policy'):
        dev['P'].add_local_sid(sr.END_B6_ENCAPS_RED, structure=sr.F3216_LIB)
    with pytest.raises(ValueError, match='names a policy'):
        dev['P'].add_local_sid(sr.END_DT46, structure=sr.F3216_LIB, policy=(1, 2))
    with pytest.raises(ValueError, match='only End.X'):
        dev['P'].add_local_sid(sr.END_DT46, structure=sr.F3216_LIB, persistent=True)


def test_a_packet_back_at_the_head_of_its_tunnel_closes_the_loop():
    """E gives the packet back to R in plain form. R meets it a second time."""
    net, dev = backbone('RE', [('R', 'E', 1)])
    steer = sr.PolicyByClass(tail(net, 'E'), ((1, GOLD),))
    dev['R'].policy_client().add(group(net, GOLD, 'E', along('R', 'E')))
    dev['R'].add_route('10.9.0.1/32', [Nexthop(policy=steer)])
    dev['E'].add_route('10.9.0.1/32', [Nexthop(interface='R')])
    net.add_demand('d', 'R', '10.9.0.1', 10, dscp=1)
    net.converge()
    assert edges(net, 'd') == {'R>E': 10, 'E>R': 10}
    assert lost(net) == {(fw.LOOP, 'E>R'): 10}
    ((seen,),) = (demand.policies for demand in net.placement.demands.values())
    assert (seen.device, seen.color, seen.delivered) == ('R', GOLD, 0)
    assert [(reason, units) for reason, _, units in seen.drops] == [(fw.LOOP, 10)]


def test_a_packet_back_at_a_segment_it_has_passed_closes_the_loop():
    """G ends the first segment and splits the traffic to E over A and H. H gives
    its half back to G, which must not split it again."""
    links = [('R', 'G', 1), ('G', 'A', 1), ('G', 'H', 1), ('A', 'E', 1), ('H', 'E', 1)]
    net, dev = backbone('RGAHE', links)
    for name in 'GE':
        dev[name].add_local_sid(sr.END, structure=sr.F3216_GIB, flavors=sr.NEXT_CSID)
    segments = sr.SegmentList((sr.NodeSeg('G'), sr.NodeSeg('E'), sr.TermSeg('E')))
    dev['R'].policy_client().add(group(net, GOLD, 'E', segments))
    dev['E'].add_loopback('svc', ipv4=('10.9.0.1/32',))
    steer = sr.PolicyByClass(tail(net, 'E'), ((1, GOLD),))
    dev['R'].add_route('10.9.0.1/32', [Nexthop(policy=steer)])
    net.add_demand('d', 'R', '10.9.0.1', 2, dscp=1)
    net.converge()
    assert net.placement.delivered_total == 2
    prefix = str(to_network(*dev['E'].node.srv6_sids.locators['sr'].prefix, 6))
    dev['H'].add_route(prefix, [Nexthop(interface='G')], distance=0)
    net.converge()
    assert edges(net, 'd') == {'R>G': 2, 'G>A': 1, 'A>E': 1, 'G>H': 1, 'H>G': 1}
    assert lost(net) == {(fw.LOOP, 'H>G'): 1}
    assert net.placement.delivered_total == 1
