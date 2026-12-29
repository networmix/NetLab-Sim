from fractions import Fraction

import pytest

from netlab_sim import bgp
from netlab_sim._base.core import Environment
from netlab_sim._model import flows
from netlab_sim._model import forwarding as fw
from netlab_sim._model.addressing import to_int
from netlab_sim._model.flows import FLUID, HASH
from netlab_sim._model.interfaces import AdminState
from tests.model.test_network import build_diamond


def A(text):
    return to_int(text)[0]


def edge(net, link_id, tx_device):
    return net.links[link_id].edge(tx_device)


def _loads(net, report):
    e = {
        'R1>R3': edge(net, 'R1:eth3--R3:eth1', 'R1'),
        'R1>R2a': edge(net, 'R1:eth1--R2:eth1', 'R1'),
        'R1>R2b': edge(net, 'R1:eth2--R2:eth2', 'R1'),
        'R2>R4': edge(net, 'R2:eth3--R4:eth1', 'R2'),
        'R3>R4': edge(net, 'R3:eth2--R4:eth2', 'R3'),
        'R3>R1': edge(net, 'R1:eth3--R3:eth1', 'R3'),
    }
    return {k: report.carried[v] for k, v in e.items()}, e


class TestFluid:
    def test_diamond_split_and_payload_accounting(self):
        net, R = build_diamond()
        net.add_demand('d1', 'R1', '10.0.0.4', 100e6)
        net.converge()
        report = net.placement
        loads, e = _loads(net, report)
        # Directed capacity and utilization use payload, without frame overhead.
        assert loads['R1>R3'] == pytest.approx(50e6)
        assert report.wire_carried[e['R1>R3']] == pytest.approx(51.7e6)
        assert loads['R1>R2a'] == pytest.approx(25e6) and loads[
            'R1>R2b'
        ] == pytest.approx(25e6)
        assert loads['R2>R4'] == pytest.approx(50e6) and loads[
            'R3>R4'
        ] == pytest.approx(50e6)
        assert loads['R3>R1'] == 0.0
        assert (
            report.delivered_total == pytest.approx(100e6)
            and not report.dropped_by_reason
        )
        assert report.utilization(e['R1>R3']) == pytest.approx(0.5)
        assert report.demands['d1'].delivered == pytest.approx(100e6)
        # A pure rate change rescales through the cached class.
        net.add_demand('d1', 'R1', '10.0.0.4', 50e6)
        net.converge()
        assert net.placement.carried[e['R1>R3']] == pytest.approx(25e6)
        assert (
            net.placement.classes[(4, A('10.0.0.4'), 0, 1000)]
            is report.classes[(4, A('10.0.0.4'), 0, 1000)]
        )

    def test_member_failure_reroutes(self):
        net, R = build_diamond(min_links=2)
        net.add_demand('d1', 'R1', '10.0.0.4', 100e6)
        net.converge()
        net.links['R1:eth1--R2:eth1'].fail()
        net.converge()
        loads, e = _loads(net, net.placement)
        assert loads['R1>R3'] == pytest.approx(100e6) and loads['R1>R2b'] == 0.0
        assert net.placement.delivered_total == pytest.approx(100e6)

    def test_stale_routing_over_failed_link_is_dropped_not_carried(self):
        net, R = build_diamond(min_links=1)
        net.add_demand('d1', 'R1', '10.0.0.4', 100e6)
        net.converge()
        # Fail the link but recompute placement only (routing still points at eth1).
        net.links['R1:eth1--R2:eth1'].fail()
        report = net.place()
        loads, e = _loads(net, report)
        assert report.offered[e['R1>R2a']] == pytest.approx(25e6)
        assert report.carried[e['R1>R2a']] == 0.0 and report.dropped[
            e['R1>R2a']
        ] == pytest.approx(25e6)
        assert report.dropped_by_reason[fw.LINK_DOWN] == pytest.approx(25e6)
        assert report.delivered_total == pytest.approx(75e6)
        net.converge()
        assert net.placement.delivered_total == pytest.approx(100e6)

    def test_loop_scc_keeps_healthy_branch(self):
        net, R = build_diamond()
        R['R4'].add_loopback('lo9', ipv4=['10.9.9.9/32'])
        R['R1'].add_route('10.9.0.0/16', [('Po1', '10.1.12.1'), ('eth3', '10.1.13.1')])
        R['R2'].add_route(
            '10.9.0.0/16', [('Po1', '10.1.12.0')]
        )  # back to R1: cycle {R1, R2}
        R['R3'].add_route('10.9.0.0/16', [('eth2', '10.1.34.1')])
        net.add_demand('loop', 'R1', '10.9.9.9', 100e6)
        net.converge()
        report = net.placement
        assert report.delivered_total == pytest.approx(50e6)
        assert report.dropped_by_reason[fw.LOOP] == pytest.approx(50e6)
        loads, e = _loads(net, report)
        assert loads['R3>R4'] == pytest.approx(50e6) and loads['R2>R4'] == 0.0

    def test_no_route_and_mtu(self):
        net, R = build_diamond()
        net.add_demand('nr', 'R1', '10.8.8.8', 10e6)
        net.add_demand('big', 'R1', '10.0.0.4', 10e6, payload_size=9000)
        net.converge()
        r = net.placement
        assert r.dropped_by_reason[fw.NO_ROUTE] == pytest.approx(10e6)
        assert r.dropped_by_reason[fw.MTU_EXCEEDED] == pytest.approx(10e6)
        assert r.demands['big'].drops[0][0] == fw.MTU_EXCEEDED


class TestLossy:
    def test_sequential_clipping_and_conservation(self):
        net, R = build_diamond()
        net.add_demand('hi', 'R1', '10.0.0.4', 120e6, priority=0)
        net.add_demand('lo', 'R1', '10.0.0.4', 100e6, priority=1)
        net.converge()
        r = net.placement
        loads, e = _loads(net, r)
        # Combined offers of 110 Mbit/s per branch exceed 100 Mbit/s of payload capacity.
        assert (
            r.carried[e['R1>R3']] <= 100e6 + 1e-6
            and r.carried[e['R3>R4']] <= 100e6 + 1e-6
        )
        hi, lo = r.demands['hi'], r.demands['lo']
        assert hi.delivered + sum(d[2] for d in hi.drops) == pytest.approx(120e6)
        assert lo.delivered + sum(d[2] for d in lo.drops) == pytest.approx(100e6)
        assert hi.delivered > lo.delivered
        assert r.dropped_by_reason[fw.CONGESTION] > 0 and r.admission == 'none'

    def test_native_plain_ip_with_numbering_available(self, monkeypatch):
        native = flows._native_replay()
        if native is None:
            pytest.skip('installed forwarding replay requires a recent Core')
        replay, convergence_error = native
        calls = []

        def track(*args):
            result = replay(*args)
            calls.append(result)
            return result

        def number(*_):
            pytest.fail('plain IP must not number LSP units')

        monkeypatch.setattr(flows, '_native_replay', lambda: (track, convergence_error))
        net, routers = build_diamond(min_links=1)
        net.lsp_units = number
        net.links['R1:eth2--R2:eth2'].fail()
        routers['R2'].interface('eth3').configure(admin=AdminState.DOWN)
        net.add_demand('first', 'R1', '10.0.0.4', 100_000_001)
        net.add_demand('second', 'R3', '10.0.0.4', 100_000_000)
        net.converge()

        assert calls
        report = net.placement
        prefix = edge(net, 'R1:eth1--R2:eth1', 'R1')
        assert report.carried[prefix] == 50_000_001
        assert (fw.NO_ROUTE, 'R2', 50_000_001) in report.demands['first'].drops
        assert report.delivered_total == 100_000_000

    def test_incomplete_native_replay_is_an_internal_error(self, monkeypatch):
        def replay(capacities, _programs, _demands):
            return tuple(capacities), ()

        monkeypatch.setattr(flows, '_native_replay', lambda: (replay, RuntimeError))
        net, _ = build_diamond(min_links=1)
        net.add_demand('d', 'R3', '10.0.0.4', 100_000_001)
        with pytest.raises(
            RuntimeError, match=r'replay_installed returned 0.*expected 1'
        ):
            net.converge()


class TestHash:
    def test_microflows_spread_and_agree_with_fluid(self):
        net, R = build_diamond()
        net.add_demand('h', 'R1', '10.0.0.4', 100e6, mode=HASH, flows=256)
        net.converge()
        r = net.placement
        loads, e = _loads(net, r)
        assert r.delivered_total == pytest.approx(100e6)
        assert abs(loads['R1>R3'] - 50e6) < 12e6
        assert loads['R1>R2a'] > 0 and loads['R1>R2b'] > 0
        assert r.demands['h'].delivered == pytest.approx(100e6)

    def test_hash_ttl_drop(self):
        from netlab_sim._model.packets import PacketTemplate

        net, R = build_diamond()
        t = PacketTemplate(4, A('10.0.0.1'), A('10.0.0.4'), ttl=1)
        net.add_demand('short', 'R1', '10.0.0.4', 10e6, mode=HASH, template=t)
        net.converge()
        assert net.placement.dropped_by_reason[fw.TTL_EXPIRED] == pytest.approx(10e6)


def test_demand_validation():
    with pytest.raises(ValueError):
        flows.make_demand('x', 'R1', '10.0.0.4', -1)
    net, R = build_diamond()
    with pytest.raises(ValueError):
        net.add_demand('x', 'R9', '10.0.0.4', 1)
    assert net.add_demand('d', 'R1', '10.0.0.4', 1).mode == FLUID


@pytest.mark.parametrize(
    'rate, options, message',
    [
        (True, {}, r"demand 'x': rate must be a finite number >= 0, got True"),
        ('5', {}, r"demand 'x': rate must be .* got '5'"),
        (float('nan'), {}, r"demand 'x': rate must be"),
        (float('inf'), {}, r"demand 'x': rate must be"),
        (-1, {}, r"demand 'x': rate must be"),
        (5, {'mode': 33}, r"demand 'x': mode must be FLUID or HASH, got 33"),
        (5, {'mode': True}, r"demand 'x': mode must be FLUID or HASH, got True"),
        (5, {'flows': 0}, r"demand 'x': flows must be a whole number >= 1"),
        (5, {'flows': 1.5}, r"demand 'x': flows must be a whole number >= 1"),
    ],
)
@pytest.mark.parametrize('peer', [False, True])
def test_invalid_demand_is_refused_before_insertion(rate, options, message, peer):
    # The same row fails alone and beside a valid fluid peer of its class.
    net, _ = build_diamond()
    if peer:
        net.add_demand('peer', 'R1', '10.0.0.4', 5)
    with pytest.raises(ValueError, match=message):
        net.add_demand('x', 'R1', '10.0.0.4', rate, **options)
    assert set(net.state.demands) == ({'peer'} if peer else set())
    net.converge()
    placed = net.placement
    assert set(placed.demands if placed else ()) == ({'peer'} if peer else set())


class TestPerDemandAccounting:
    """Per-demand delivery is exact per source even when sources share a class."""

    def test_two_sources_one_lossy_path(self):
        net, R = build_diamond(min_links=2)
        net.add_demand('d1', 'R1', '10.0.0.4', 100e6)  # via R2 and R3
        net.add_demand('d2', 'R3', '10.0.0.4', 100e6)  # direct
        R['R2'].interface('eth3').configure(
            admin=AdminState.DOWN
        )  # R2 loses its route: R1's half drops
        net.converge()
        rep = net.state.placement
        d1, d2 = rep.demands['d1'], rep.demands['d2']
        # Arrivals 50M and 100M contend at R3→R4. Only 100M pass, split 1:2.
        assert (d1.delivered, d2.delivered) == (33_333_333, 66_666_667)
        e34 = edge(net, 'R3:eth2--R4:eth2', 'R3')
        assert d1.drops == (
            (fw.CONGESTION, f'edge:{e34}', 16_666_667),
            (fw.NO_ROUTE, 'R2', 50e6),
        )
        assert d2.drops == ((fw.CONGESTION, f'edge:{e34}', 33_333_333),)
        assert rep.delivered_total == 100e6
        assert dict(rep.dropped_by_reason) == {fw.NO_ROUTE: 50e6, fw.CONGESTION: 50e6}
        # per-source results are attributed edges too
        e13 = edge(net, 'R1:eth3--R3:eth1', 'R1')
        assert dict(d1.edges)[e13] == pytest.approx(50e6)
        assert dict(d1.edges)[e34] == pytest.approx(50e6)
        assert dict(d2.edges) == {e34: pytest.approx(100e6)}
        # the class-level edge loads are the sum
        assert rep.offered[e34] == pytest.approx(150e6)
        key = next(iter(rep.classes))
        assert [s for s, _ in rep.classes[key].per_source] == ['R1', 'R3']

    def test_per_source_results_are_cached(self):
        net, R = build_diamond(min_links=2)
        net.add_demand('d1', 'R1', '10.0.0.4', 100e6)
        net.add_demand('d2', 'R3', '10.0.0.4', 100e6)
        R['R2'].interface('eth3').configure(admin=AdminState.DOWN)
        net.converge()
        before = net.state.placement
        key = next(iter(before.classes))
        net.remove_demand('d2')
        net.add_demand('d2', 'R3', '10.0.0.4', 20e6)
        net.converge()
        after = net.state.placement
        assert after.classes[key] is not before.classes[key]  # sources changed
        net.remove_demand('d1')
        net.add_demand('d1', 'R1', '10.0.0.4', 100e6)
        net.converge()
        assert net.state.placement.classes[key] is after.classes[key]
        assert net.state.placement.demands['d1'].delivered == pytest.approx(50e6)
        assert net.state.placement.demands['d2'].delivered == pytest.approx(20e6)

    def test_no_loss_means_full_delivery_per_demand(self):
        net, R = build_diamond(min_links=2)
        net.add_demand('d1', 'R1', '10.0.0.4', 100e6)
        net.add_demand('d2', 'R3', '10.0.0.4', 10e6)
        net.converge()
        rep = net.state.placement
        assert rep.demands['d1'].delivered == pytest.approx(100e6)
        assert rep.demands['d2'].delivered == pytest.approx(10e6)
        assert rep.demands['d1'].drops == () and rep.demands['d2'].drops == ()
        key = next(iter(rep.classes))
        # Discrete units and direction loads belong to individual claims.
        assert [s for s, _ in rep.classes[key].per_source] == ['R1', 'R3']

    def test_removing_the_last_demand_empties_the_report(self):
        net, R = build_diamond(min_links=2)
        net.add_demand('d1', 'R1', '10.0.0.4', 100e6)
        net.converge()
        assert net.state.placement.delivered_total == pytest.approx(100e6)
        net.remove_demand('d1')
        net.converge()
        rep = net.state.placement
        assert rep is not None
        assert rep.delivered_total == 0.0 and len(rep.demands) == 0
        assert rep.max_utilization() == 0.0

    def test_removing_the_last_demand_timed(self):
        from netlab_sim._runtime import Simulation

        net, R = build_diamond(min_links=2)
        net.add_demand('d1', 'R1', '10.0.0.4', 100e6)
        env = Environment()
        sim = Simulation(env, net)
        sim.at(5, lambda: net.remove_demand('d1'))
        sim.run_until(6)
        assert sim.timeline.stage_names(5) == ['placement']
        assert net.state.placement.delivered_total == 0.0
        assert sim.timeline.delivered_series() == [(0, pytest.approx(100e6)), (5, 0.0)]


class TestLossAttributionAndReuse:
    def test_lossy_units_small_demand_fits(self):
        net, R = build_diamond()
        net.add_demand('d1', 'R1', '10.0.0.3', 1e6)  # 1 Mbit/s over a 100 Mbit/s link
        net.converge()
        r = net.placement
        assert r.delivered_total == pytest.approx(1e6)
        assert dict(r.dropped_by_reason) == {}
        e = edge(net, 'R1:eth3--R3:eth1', 'R1')
        assert r.carried[e] == pytest.approx(1e6)

    def test_lossy_clips_at_payload_capacity(self):
        net, R = build_diamond()
        net.add_demand('d1', 'R1', '10.0.0.3', 120e6)  # more than the 100 Mbit/s link
        net.converge()
        r = net.placement
        e = edge(net, 'R1:eth3--R3:eth1', 'R1')
        assert r.carried[e] == pytest.approx(100e6)
        assert r.delivered_total == pytest.approx(100e6)
        assert r.dropped_by_reason[fw.CONGESTION] == pytest.approx(120e6 - 100e6)
        assert r.dropped[e] == pytest.approx(120e6 - 100e6)

    def test_lossy_applies_to_hash_demands(self):
        net, R = build_diamond()
        net.add_demand('h', 'R1', '10.0.0.3', 200e6, mode=HASH, flows=4)
        net.converge()
        r = net.placement
        e = edge(net, 'R1:eth3--R3:eth1', 'R1')
        assert r.carried[e] == pytest.approx(100e6)
        assert r.delivered_total == pytest.approx(100e6)
        assert r.dropped_by_reason[fw.CONGESTION] == pytest.approx(200e6 - 100e6)
        assert r.demands['h'].delivered + sum(
            d[2] for d in r.demands['h'].drops
        ) == pytest.approx(200e6)

    def test_numeric_device_names_are_not_edges(self):
        from netlab_sim._model.network import Network

        net = Network()
        a, b = net.add_device('123'), net.add_device('R2')
        a.add_loopback('lo0', ipv4=['10.0.0.1/32'])
        b.add_loopback('lo0', ipv4=['10.0.0.2/32'])
        net.add_p2p(
            a, 'eth1', b, 'eth1', ipv4=('10.1.12.0/31', '10.1.12.1/31'), speed=1e9
        )
        net.add_demand('d', '123', '10.9.9.9', 1e6)
        net.converge()
        r = net.placement
        assert r.demands['d'].drops == (('NO_ROUTE', '123', pytest.approx(1e6)),)
        assert sum(r.dropped) == 0.0  # a device drop is not charged to an edge
        assert flows.edge_of_location('123') is None
        assert flows.edge_of_location('edge:7') == 7

    def test_cache_survives_an_equal_report(self):
        net, R = build_diamond()
        net.add_demand('d1', 'R1', '10.0.0.4', 100e6)
        net.converge()
        first = net.placement
        R['R1'].interface('eth3').configure(
            description='uplink'
        )  # no forwarding change
        net.converge()
        second = net.placement
        assert second.version == first.version
        assert second.deps['R1'] is not first.deps['R1']
        net.place()
        third = net.placement
        key = next(iter(third.classes))
        assert third.classes[key] is second.classes[key]
        assert third is second


def test_a_placement_stands_while_nothing_it_reads_changes(monkeypatch):
    net, R = build_diamond()
    net.add_demand('d1', 'R1', '10.0.0.4', 100e6)
    net.converge()
    first, walks = net.placement, []
    walk = flows.walk_class
    monkeypatch.setattr(
        flows, 'walk_class', lambda *a, **k: walks.append(1) or walk(*a, **k)
    )
    plan = flows._plan
    monkeypatch.setattr(
        flows, '_plan', lambda *a, **k: walks.append(1) or plan(*a, **k)
    )
    net.place()
    assert net.placement is first and not walks

    # Each of these reaches the placement by another way: a demand, a link on
    # the path, a source that is off.
    net.remove_demand('d1')
    net.add_demand('d1', 'R1', '10.0.0.4', 50e6)
    net.converge()
    assert net.placement.demands['d1'].delivered == pytest.approx(50e6)
    R['R1'].interface('eth3').configure(admin=AdminState.DOWN)
    net.converge()
    assert walks
    before = net.placement
    R['R1'].configure(enabled=False)
    net.converge()
    assert net.placement is not before
    assert net.placement.demands['d1'].excused == pytest.approx(50e6)
    R['R1'].configure(enabled=True)
    net.converge()
    assert net.placement.demands['d1'].excused == 0


class TestScc:
    @staticmethod
    def _reference(nodes, succ):
        """The recursive Tarjan the iterative one replaced (reference only)."""
        import sys

        sys.setrecursionlimit(max(sys.getrecursionlimit(), 20000))
        index, low, on_stack, stack, comps = {}, {}, set(), [], []
        counter = 0

        def visit(v):
            nonlocal counter
            index[v] = low[v] = counter
            counter += 1
            stack.append(v)
            on_stack.add(v)
            for w in succ.get(v, ()):
                if w not in index:
                    visit(w)
                    low[v] = min(low[v], low[w])
                elif w in on_stack:
                    low[v] = min(low[v], index[w])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                comps.append(sorted(comp))

        for v in nodes:
            if v not in index:
                visit(v)
        return comps

    def test_iterative_matches_reference_on_random_graphs(self):
        import random

        rng = random.Random(5)
        for _trial in range(40):
            n = rng.randint(1, 40)
            nodes = [str(i) for i in range(n)]
            succ = {
                v: sorted(rng.sample(nodes, rng.randint(0, min(4, n)))) for v in nodes
            }
            assert bgp.components_of(nodes, succ) == self._reference(nodes, succ)

    def test_deep_chain_and_deep_cycle(self):
        n = 20000
        nodes = [str(i) for i in range(n)]
        chain = {str(i): [str(i + 1)] for i in range(n - 1)}
        chain[str(n - 1)] = []
        comps = bgp.components_of(nodes, chain)
        assert len(comps) == n and comps[0] == [str(n - 1)]
        cycle = dict(chain)
        cycle[str(n - 1)] = ['0']
        comps = bgp.components_of(nodes, cycle)
        assert len(comps) == 1 and len(comps[0]) == n


class TestTinyRates:
    def test_tiny_rate_alone_is_conserved(self):
        net, R = build_diamond()
        net.q = Fraction(1, 10**12)
        net.add_demand('tiny', 'R1', '10.0.0.4', 1e-8)
        net.converge()
        r = net.placement
        assert r.demands['tiny'].delivered == pytest.approx(1e-8, rel=1e-9)
        assert r.demands['tiny'].drops == ()

    def test_mixed_magnitudes_keep_every_share(self):
        net, R = build_diamond()
        net.q = Fraction(1, 10**12)
        net.add_demand('big', 'R1', '10.0.0.4', 1e8)
        net.add_demand('tiny', 'R1', '10.0.0.4', 1e-8)
        net.add_demand('mid', 'R3', '10.0.0.4', 3.0)
        net.converge()
        r = net.placement
        for name, rate in (('big', 1e8), ('tiny', 1e-8), ('mid', 3.0)):
            d = r.demands[name]
            assert d.delivered + sum(x[2] for x in d.drops) == pytest.approx(
                rate, rel=1e-9
            )
        assert r.delivered_total == pytest.approx(1e8 + 1e-8 + 3.0)

    def test_lossy_tiny_share_is_not_rounded_away(self):
        net, R = build_diamond()
        net.q = Fraction(1, 10**12)
        net.add_demand(
            'hog', 'R1', '10.0.0.3', 100e6, priority=0
        )  # fills the 100 Mbit/s link
        net.add_demand(
            'tiny', 'R1', '10.0.0.3', 1e-3, priority=1
        )  # 1e-11 of the residual
        net.converge()
        r = net.placement
        tiny = r.demands['tiny']
        assert tiny.delivered + sum(x[2] for x in tiny.drops) == pytest.approx(
            1e-3, rel=1e-9
        )
        hog = r.demands['hog']
        assert hog.delivered + sum(x[2] for x in hog.drops) == pytest.approx(100e6)


def test_profile_cache_keeps_individual_offers_and_current_version(monkeypatch):
    net, _ = build_diamond()

    def offer(rate):
        net.add_demand('left', 'R1', '10.0.0.3', rate)
        net.add_demand('right', 'R1', '10.0.0.4', 100 - rate)

    offer(1)
    net.converge()
    initial = net.placement
    net._profile_placements = flows.ProfilePlacements(net.state)
    calls = []
    original = flows.derive_placement

    def place(state, *args, **kwargs):
        calls.append(state.demands['left'].rate)
        return original(state, *args, **kwargs)

    monkeypatch.setattr(flows, 'derive_placement', place)
    offer(2)
    assert net.place().demands['right'].offered == 98
    offer(1)
    again = net.place()
    assert again.demands == initial.demands
    assert again.version == initial.version + 2
    assert net.place() is again
    assert calls == [2]
    # The first offer must age out even when no network event intervenes.
    for rate in range(3, 66):
        offer(rate)
        net.place()
    offer(1)
    assert net.place().demands == initial.demands
    assert calls == list(range(2, 66)) + [1]
    # A fork must not carry the run's retained reports.
    assert net.fork()._profile_placements is None
