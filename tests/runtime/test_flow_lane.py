"""Loss and directional loads from native placement snapshots."""

from dataclasses import replace
from fractions import Fraction

import pytest

from netlab_sim._base.core import Environment
from netlab_sim._model import forwarding as fw
from netlab_sim._model import srv6 as sr
from netlab_sim._model.addressing import AddressFamily, to_int
from netlab_sim._model.contracts import STATIC
from netlab_sim._model.flows import FLUID, HASH
from netlab_sim._model.igp import oracle_igp
from netlab_sim._model.interfaces import AdminState
from netlab_sim._model.network import Network
from netlab_sim._model.packets import PacketTemplate
from netlab_sim._model.routing import Nexthop
from netlab_sim._model.state import FloatArray
from netlab_sim._runtime import Simulation
from tests.model.test_network import build_diamond
from tests.model.test_policies import diamond as srv6_diamond

G = 10**9
DIAMOND = ('AB', 'AC', 'BD', 'CD')


def ip(node):
    return f'10.0.0.{ord(node) - 64}'


def topology(edges, *, capacity=11, fib=None, oracle=True, q=G):
    net = Network(q=q)
    devices, links, peer = {}, {}, {}
    with net.batch():
        for node in sorted(set(''.join(edges))):
            delay = 0.2 if fib is None else fib.get(node, 0.2)
            devices[node] = net.add_device(node, fib_update_time=delay)
            devices[node].add_loopback('lo0', ipv4=[f'{ip(node)}/32'])
        for index, (left, right) in enumerate(edges):
            first, second = f'10.1.{index}.0', f'10.1.{index}.1'
            peer[left, right] = second
            peer[right, left] = first
            links[left + right] = net.add_p2p(
                devices[left],
                f'eth{right}',
                devices[right],
                f'eth{left}',
                speed=capacity * G,
                ipv4=(f'{first}/31', f'{second}/31'),
            )
        if oracle:
            net.add_source(oracle_igp)
    return net, devices, links, peer


def lost(series, offer, start, end):
    return sum(
        (offer - rate) * (min(right, end) - max(left, start))
        for (left, rate), right in zip(
            series, [*(t for t, _ in series[1:]), end], strict=True
        )
        if min(right, end) > max(left, start)
    )


def test_explicit_placement_reads_native_link_capacity_without_demands():
    net, _, links, _ = topology(('AB',), capacity=8)
    link = links['AB']
    edges = link.edge('A'), link.edge('B')
    sim = Simulation(Environment(), net)
    sim.at(0, link.fail)
    sim.at(1, link.restore)
    sim.run_until(0.5)
    assert net.placement is None
    report = net.place()
    assert not report.demands
    assert tuple(report.capacity[edge] for edge in edges) == (0, 0)
    sim.run()
    report = net.place()
    assert not report.demands
    assert tuple(report.capacity[edge] for edge in edges) == (8 * G, 8 * G)


def test_removing_last_native_demand_clears_placement():
    net, _, links, _ = topology(('AB',), capacity=8)
    sim = Simulation(Environment(), net)
    sim.at(0, lambda: net.add_demand('d', 'A', ip('B'), G))
    sim.run()
    edge = links['AB'].edge('A')
    assert net.placement.demands['d'].delivered == G
    assert net.placement.carried[edge] == G
    sim.at(1, lambda: net.remove_demand('d'))
    sim.run()
    assert not net.placement.demands
    assert net.placement.carried[edge] == 0


def test_transient_loop_charges_only_the_closing_share():
    net, _, links, _ = topology(DIAMOND, fib={'B': 0.05})
    net.add_demand('d', 'B', ip('D'), 10 * G)
    sim = Simulation(Environment(), net)
    sim.at(1, links['BD'].fail)
    sim.run_until(2)

    # B cannot send for 0.05 s. For the next 0.15 s only A's return share is lost.
    assert lost(sim.timeline.delivered_series('d'), 10 * G, 1, 2) / G == pytest.approx(
        1.25
    )
    report = sim.timeline.snapshot_at(1.1).placement
    closing = links['AB'].edge('A')
    assert report.carried[links['AB'].edge('B')] == 10 * G
    assert (
        report.carried[closing]
        == report.offered[closing]
        == report.dropped[closing]
        == 5 * G
    )
    assert report.demands['d'].drops == ((fw.LOOP, f'edge:{closing}', 5 * G),)


def test_two_splitting_routers_lose_one_share_in_four():
    net, devices, links, peer = topology(('SD', 'SX', 'XD'), oracle=False)
    with net.batch():
        for source, hops in [('S', ('D', 'X')), ('X', ('D', 'S'))]:
            devices[source].add_route(
                f'{ip("D")}/32', [(f'eth{hop}', peer[source, hop]) for hop in hops]
            )
        net.add_demand('d', 'S', ip('D'), 4 * G)
    net.converge()
    rep = net.placement

    assert rep.demands['d'].delivered == 3 * G
    assert rep.demands['d'].drops == ((fw.LOOP, f'edge:{links["SX"].edge("X")}', G),)
    assert [
        rep.carried[links[link].edge(node)] / G
        for link, node in [('SD', 'S'), ('SX', 'S'), ('XD', 'X'), ('SX', 'X')]
    ] == [2, 2, 1, 1]


@pytest.mark.parametrize('capacity', [11, 1000])
@pytest.mark.parametrize('mode', [FLUID, HASH])
def test_forwarding_capture_only_refuses_during_loop(capacity, mode):
    net, _, links, _ = topology(DIAMOND, fib={'B': 0.05}, capacity=capacity)
    net.add_demand('d', 'B', ip('D'), 8 * G, mode=mode, flows=8)
    sim = Simulation(Environment(), net)
    sim.at(1, links['BD'].fail)
    sim.run_until(2)
    absent = sim.timeline.forwarding_at(-1)
    assert (absent.snapshot, absent.reason) == (None, 'snapshot-unavailable')
    assert sim.timeline.forwarding_at(1.1).snapshot is None
    assert sim.timeline.forwarding_at(1.1).reason == 'loop'
    for time in (0, 1.21):
        capture = sim.timeline.forwarding_at(time)
        assert capture.reason is None
        assert capture.snapshot is sim.timeline.snapshot_at(time)


@pytest.mark.parametrize(
    'capacity,rates,priorities,want',
    [
        (10, (6, 6), (0, 0), (5, 5)),
        (10, (8, 8), (0, 1), (8, 2)),
        (12, (4, 12), (0, 0), (3, 9)),
    ],
)
def test_a_binding_direction_shares_within_priority(capacity, rates, priorities, want):
    net, _, links, _ = topology(('AB',), capacity=capacity)
    for name, rate, priority in zip(('a', 'b'), rates, priorities, strict=True):
        net.add_demand(name, 'A', ip('B'), rate * G, priority=priority)
    sim = Simulation(Environment(), net)
    rep = sim.timeline.snapshot_at(0).placement
    edge = links['AB'].edge('A')
    assert [rep.demands[n].delivered for n in ('a', 'b')] == [v * G for v in want]
    assert [rep.demands[n].offered for n in ('a', 'b')] == [v * G for v in rates]
    assert rep.carried[edge] == capacity * G
    assert rep.offered[edge] == sum(rates) * G
    assert rep.dropped[edge] == (sum(rates) - capacity) * G
    assert [rep.demands[n].drops for n in ('a', 'b')] == [
        ((fw.CONGESTION, f'edge:{edge}', (rate - got) * G),) if rate > got else ()
        for rate, got in zip(rates, want, strict=True)
    ]


def test_split_remainder_loses_four_on_the_cut_branch():
    net, _, links, _ = topology(DIAMOND + ('AE', 'ED'), capacity=10)
    net.add_demand('d', 'A', ip('D'), 10 * G)
    sim = Simulation(Environment(), net)
    assert [net.placement.carried[links[e].edge('A')] for e in ('AB', 'AC', 'AE')] == [
        4 * G,
        3 * G,
        3 * G,
    ]
    sim.at(1, links['BD'].fail)
    sim.run_until(2)
    assert lost(sim.timeline.delivered_series('d'), 10 * G, 1, 2) / G == pytest.approx(
        0.8
    )


def test_weighted_group_uses_highest_averages_not_first_address():
    net, devices, links, peer = topology(('AB', 'AC', 'BD', 'CD'), oracle=False)
    with net.batch():
        devices['A'].add_route(
            f'{ip("D")}/32',
            [
                Nexthop(
                    'ethB', to_int(peer['A', 'B'])[0], AddressFamily.IPV4, weight=1
                ),
                Nexthop(
                    'ethC', to_int(peer['A', 'C'])[0], AddressFamily.IPV4, weight=3
                ),
            ],
        )
        for router in ('B', 'C'):
            devices[router].add_route(f'{ip("D")}/32', [('ethD', peer[router, 'D'])])
        net.add_demand('d', 'A', ip('D'), G)
    net.converge()
    assert [net.placement.carried[links[e].edge('A')] for e in ('AB', 'AC')] == [0, G]


def test_drops_on_one_direction_leave_only_survivors_to_compete_downstream():
    net, _, links, _ = topology(('AB', 'BC'), capacity=10)
    for name, source, target in [('ab', 'A', 'B'), ('ac', 'A', 'C'), ('bc', 'B', 'C')]:
        net.add_demand(name, source, ip(target), 10 * G)
    net.converge()
    rep = net.placement
    assert [rep.demands[n].delivered / G for n in ('ab', 'ac', 'bc')] == [5, 3, 7]
    assert rep.offered[links['BC'].edge('B')] == 15 * G
    assert rep.carried[links['BC'].edge('B')] == 10 * G


def test_settled_run_matches_static_placement_at_same_quantum():
    net, _, links, _ = topology(DIAMOND, capacity=3, q=Fraction(G, 2))
    net.add_demand('a', 'A', ip('D'), 5 * G / 2)
    net.add_demand('b', 'A', ip('D'), 5 * G / 2)
    static = net.fork()
    static.links[links['BD'].id].fail()
    static.converge()
    sim = Simulation(Environment(), net)
    sim.at(1, links['BD'].fail)
    sim.run_until(2)
    timed = sim.timeline.snapshot_at(1.75).placement
    assert static.placement.q == timed.q == G / 2
    assert timed.demands == static.placement.demands
    assert timed.carried == static.placement.carried
    edge = links['AC'].edge('A')
    assert timed.carried[edge] == 3 * G
    assert (timed.demands['a'].delivered, timed.demands['b'].delivered) == (
        1.5 * G,
        1.5 * G,
    )


def test_controlled_admission_refuses_binding_and_removed_names_are_unknown():
    net, _, links, _ = topology(('AB',), capacity=3)
    net.admission = 'controlled'
    net.add_demand('d', 'A', ip('B'), 3 * G)
    net.converge()
    assert net.placement.carried[links['AB'].edge('A')] == 3 * G
    net.add_demand('d', 'A', ip('B'), 4 * G)
    with pytest.raises(
        ValueError,
        match=r"controlled admission binds on 'A:ethB--B:ethA', priority 0, demands \['d'\]",
    ):
        net.converge()
    with pytest.raises(AttributeError, match='set_capacity_model'):
        net.set_capacity_model('lossy')
    with pytest.raises(TypeError, match='capacity_model'):
        Network(**{'capacity_model': 'lossy'})


@pytest.mark.parametrize('escape_weight', [1, 3])
def test_two_histories_can_both_round_toward_the_escape(
    escape_weight,
):
    net, routers, links, peer = topology(('SU', 'SX', 'UM', 'XM', 'MD'), oracle=False)
    with net.batch():
        for name, next_ in [('S', ('U', 'X')), ('U', ('M',)), ('X', ('M',))]:
            routers[name].add_route(
                f'{ip("D")}/32', [(f'eth{hop}', peer[name, hop]) for hop in next_]
            )
        routers['M'].add_route(
            f'{ip("D")}/32',
            [
                Nexthop(
                    'ethU', to_int(peer['M', 'U'])[0], AddressFamily.IPV4, weight=1
                ),
                Nexthop(
                    'ethD',
                    to_int(peer['M', 'D'])[0],
                    AddressFamily.IPV4,
                    weight=escape_weight,
                ),
            ],
        )
        net.add_demand('d', 'S', ip('D'), 2 * G)
    net.converge()
    assert net.placement.demands['d'].delivered == 2 * G
    assert net.placement.carried[links['MD'].edge('M')] == 2 * G
    assert not net.placement.demands['d'].drops


def test_a_combined_claim_is_shared_before_its_sources():
    net, _, links, _ = topology(('AC', 'BC', 'CD'), capacity=2)
    net.add_demand('a.z', 'A', ip('D'), 4 * G, claim='a')
    net.add_demand('a.a', 'B', ip('D'), 4 * G, claim='a')
    net.add_demand('b', 'C', ip('D'), 8 * G)
    # Only the shared bottleneck is narrow.
    for name in ('AC', 'BC'):
        links[name].configure(capacity=10 * G)
    net.converge()
    # a and b each claim 8 and get one. A takes a's source tie.
    assert [net.placement.demands[n].delivered for n in ('a.z', 'a.a', 'b')] == [
        G,
        0,
        G,
    ]


def test_half_quantum_rounds_capacity_down_and_offer_up_once():
    # 1.5 units of capacity hold one; an offer of 2.5 units needs three.
    net, _, links, _ = topology(('AB',), capacity=1.5, q=G)
    net.add_demand('d', 'A', ip('B'), 2.5 * G)
    net.converge()
    report = net.placement
    edge = links['AB'].edge('A')
    assert report.capacity[edge] == G
    assert (report.demands['d'].offered, report.demands['d'].delivered) == (
        3 * G,
        G,
    )
    assert report.demands['d'].drops == ((fw.CONGESTION, f'edge:{edge}', 2 * G),)


@pytest.mark.parametrize('q', [0, -1, float('inf'), float('nan'), True])
def test_bad_quantum_refuses_before_placement(q):
    net = Network(q=q)
    with pytest.raises(ValueError, match='q must be a positive finite number'):
        net.place()
    assert net.placement is None


def test_removed_admission_value_is_unknown():
    net = Network(admission='lossy')
    with pytest.raises(ValueError, match="^unknown admission 'lossy'$"):
        net.place()
    assert net.placement is None


@pytest.mark.parametrize('traffic_elsewhere', [False, True])
def test_capture_finds_an_unentered_cycle_in_second_half_of_prefix(traffic_elsewhere):
    net, router, _, peer = topology(('AB',), oracle=False)
    router['A'].add_route('203.0.113.0/24', [('ethB', peer['A', 'B'])])
    router['B'].add_route('203.0.113.0/24', [('ethA', peer['B', 'A'])])
    # At .0 both routers do not form a loop. The cycle starts at .128.
    router['A'].add_route('203.0.113.0/25', ['blackhole'])
    if traffic_elsewhere:
        net.add_demand('other', 'A', peer['A', 'B'], G, mode=HASH)
    sim = Simulation(Environment(), net)
    capture = sim.timeline.forwarding_at(0)
    assert (capture.snapshot, capture.reason) == (None, 'loop')
    if traffic_elsewhere:
        assert net.placement.demands['other'].delivered == G
        assert net.placement.dropped_by_reason.get(fw.LOOP) is None
    sim.at(1, lambda: router['A'].add_route('203.0.113.128/25', ['blackhole']))
    sim.run_until(2)
    capture = sim.timeline.forwarding_at(2)
    assert capture.reason is None
    assert capture.snapshot is sim.timeline.snapshot_at(2)


@pytest.mark.parametrize('order', [('AB', 'CD'), ('CD', 'AB')])
@pytest.mark.parametrize('at', [0, 1])
@pytest.mark.parametrize('removed', [False, True])
def test_a_removed_link_leaves_the_utilization_series(order, at, removed):
    """A failed link is unused, and a removed one has no utilization."""
    net, router, links, _ = topology(order, capacity=10)
    net.add_demand('d', 'C', ip('D'), 4 * G)
    sim = Simulation(Environment(), net)
    link = links['AB']
    edge = link.edge('A')
    sim.at(at, (lambda: net.remove_device('B')) if removed else link.fail)
    sim.run_until(at + 0.1)
    before = [(0, 0.0)] if at else []
    after = [] if removed else [(at, 0.0)]
    assert sim.timeline.utilization_series(edge) == before + after
    last = [e for e in sim.timeline.placement_events() if e.time == at][-1]
    assert last.utilization(edge) == (None if removed else 0.0)
    (*_, kept) = sim.timeline.utilization_series(links['CD'].edge('C'))
    assert kept == (at, 0.4)


def test_failed_direction_reports_zero_utilization():
    net, _, links, _ = topology(('AB',), capacity=10)
    net.add_demand('d', 'A', ip('B'), 4 * G)
    sim = Simulation(Environment(), net)
    edge = links['AB'].edge('A')
    sim.at(1, links['AB'].fail)
    sim.run_until(2)
    report = sim.timeline.snapshot_at(1).placement
    assert report.capacity[edge] == report.carried[edge] == 0
    assert report.utilization(edge) == 0.0
    assert sim.timeline.utilization_series(edge) == [(0, 0.4), (1, 0.0), (1.2, 0.0)]

    bad = FloatArray.from_iterable(
        1 if e == edge else 0 for e in range(report.edge_count)
    )
    event = next(e for e in sim.timeline.placement_events() if e.time == 1)
    assert event.utilization(edge) == 0.0
    for sample in (report, event):
        with pytest.raises(ValueError, match='nonzero carried rate at zero capacity'):
            replace(sample, carried=bad).utilization(edge)


def test_claim_splits_between_sources_before_their_entries():
    net, _, links, _ = topology(('XC', 'YC', 'CD'), capacity=3)
    for name in ('x1', 'x2', 'x3'):
        net.add_demand(name, 'X', ip('D'), G, claim='c')
    net.add_demand('y', 'Y', ip('D'), 3 * G, claim='c')
    net.converge()
    report = net.placement
    # X and Y each arrive with 3. X keeps 2 and Y 1. X's first two entries pass.
    assert [report.demands[name].delivered for name in ('x1', 'x2', 'x3', 'y')] == [
        G,
        G,
        0,
        G,
    ]
    edge = links['CD'].edge('C')
    assert (report.offered[edge], report.carried[edge], report.dropped[edge]) == (
        6 * G,
        3 * G,
        3 * G,
    )


def test_capture_inspects_ipv6_next_hops_on_zero_capacity_directions():
    net = Network()
    a, b = net.add_device('A'), net.add_device('B')
    link = net.add_p2p(a, 'out', b, 'out', ipv6=('2001:db8::/127', '2001:db8::1/127'))
    link.configure(capacity=0)
    a.add_route('2001:db8:1::/48', [('out', '2001:db8::1')])
    b.add_route('2001:db8:1::/48', [('out', '2001:db8::')])
    sim = Simulation(Environment(), net)
    assert sim.timeline.forwarding_at(0).reason == 'loop'
    sim.at(1, lambda: b.add_route('2001:db8:1::/48', ['blackhole']))
    sim.run_until(2)
    assert sim.timeline.forwarding_at(2).reason is None


@pytest.mark.parametrize(
    'af,length',
    [
        (AddressFamily.IPV4, 29),
        (AddressFamily.IPV4, 30),
        (AddressFamily.IPV4, 31),
        (AddressFamily.IPV6, 64),
        (AddressFamily.IPV6, 126),
        (AddressFamily.IPV6, 127),
    ],
)
def test_converged_numbered_triangle_has_no_installed_cycle(af, length):
    net = Network()
    with net.batch():
        routers = [net.add_device(name) for name in ('A', 'B', 'C')]
        for index, (left, right) in enumerate(((0, 1), (1, 2), (2, 0))):
            start = 0 if length in (31, 127) else 1
            base = (
                f'10.1.{index}.' if af == AddressFamily.IPV4 else f'2001:db8:{index}::'
            )
            addresses = (f'{base}{start}/{length}', f'{base}{start + 1}/{length}')
            settings = {'ipv4' if af == AddressFamily.IPV4 else 'ipv6': addresses}
            net.add_p2p(
                routers[left], f'e{right}', routers[right], f'e{left}', **settings
            )
        net.add_source(oracle_igp)
    sim = Simulation(Environment(), net)
    capture = sim.timeline.forwarding_at(0)
    assert capture.reason is None
    assert capture.snapshot is sim.state


def test_capture_checks_owned_link_address_inside_a_stale_connected_prefix():
    net = Network()
    with net.batch():
        a = net.add_device('A', fib_update_time=0.5)
        b = net.add_device('B', fib_update_time=0.01)
        c = net.add_device('C', fib_update_time=0.01)
        for i, router in enumerate((a, b, c), 1):
            router.add_loopback('lo0', ipv4=[f'10.0.0.{i}/32'])
        net.add_p2p(a, 'ethB', b, 'ethA', ipv4=('10.1.0.1/29', '10.1.0.5/29'))
        net.add_p2p(b, 'ethC', c, 'ethB', ipv4=('10.1.1.0/31', '10.1.1.1/31'))
        net.add_p2p(c, 'ethA', a, 'ethC', ipv4=('10.1.2.0/31', '10.1.2.1/31'))
        a.interface('ethB').configure(carrier_delay_down=0.5)
        net.add_source(oracle_igp)
    sim = Simulation(Environment(), net)
    sim.at(1, lambda: b.interface('ethA').configure(admin=AdminState.DOWN))
    sim.run_until(3)

    # B withdraws its /32 for .5. While A keeps the connected /29, only
    # B's own address .5 completes A→B→C→A, not the nearby unowned .2.
    times = (0.5, 1.05, 1.3, 2.5)
    assert [sim.timeline.forwarding_at(t).reason for t in times] == [
        None,
        'loop',
        'loop',
        None,
    ]


@pytest.mark.parametrize('mode', [FLUID, HASH])
@pytest.mark.parametrize(
    'af,addresses,dst,owned',
    [
        (AddressFamily.IPV4, ('10.1.0.1/30', '10.1.0.2/30'), '10.1.0.3', False),
        (AddressFamily.IPV4, ('10.1.0.1/30', '10.1.0.2/30'), '10.1.0.0', False),
        (AddressFamily.IPV4, ('10.1.0.1/30', '10.1.0.3/30'), '10.1.0.3', False),
        (AddressFamily.IPV4, ('10.1.0.1/29', '10.1.0.2/29'), '10.1.0.5', False),
        (AddressFamily.IPV4, ('10.1.0.1/30', '10.1.0.2/30'), '10.1.0.2', True),
        (AddressFamily.IPV4, ('10.1.0.1/31', '10.1.0.0/31'), '10.1.0.0', True),
        (
            AddressFamily.IPV6,
            ('2001:db8::1/64', '2001:db8::2/64'),
            '2001:db8::3',
            False,
        ),
        (AddressFamily.IPV6, ('2001:db8::1/127', '2001:db8::/127'), '2001:db8::', True),
    ],
)
def test_connected_route_resolves_only_owned_link_addresses(
    af, addresses, dst, owned, mode
):
    net = Network(q=G)
    a, b = net.add_device('A'), net.add_device('B')
    settings = {'ipv4' if af == AddressFamily.IPV4 else 'ipv6': addresses}
    link = net.add_p2p(a, 'out', b, 'out', **settings)
    net.add_demand('d', 'A', dst, G, mode=mode)
    net.converge()
    template = PacketTemplate(af, to_int(addresses[0].split('/')[0])[0], to_int(dst)[0])
    trace = net.trace(a, template.to_packet())
    report = net.placement
    edge = link.edge('A')
    if owned:
        assert (trace.path, trace.outcome, trace.reason) == (
            ('A', 'B'),
            fw.DELIVER,
            None,
        )
        assert report.demands['d'].delivered == report.carried[edge] == G
        assert report.demands['d'].drops == ()
    else:
        assert (trace.path, trace.outcome, trace.reason) == (
            ('A',),
            fw.DROP,
            fw.ADJ_UNRESOLVED,
        )
        assert report.demands['d'].drops == ((fw.ADJ_UNRESOLVED, 'A', G),)
        assert dict(report.dropped_by_reason) == {fw.ADJ_UNRESOLVED: G}
        assert (
            report.demands['d'].delivered
            == report.offered[edge]
            == report.carried[edge]
            == 0
        )


@pytest.mark.parametrize('compressed', [False, True])
@pytest.mark.parametrize('terminal', ['R2', 'R4'])
def test_capture_follows_encapsulation_to_inner_lookup(compressed, terminal):
    net, routers = srv6_diamond(compressed=compressed)
    segments = (
        (sr.NodeSeg('R2'), sr.TermSeg('R2'))
        if terminal == 'R2'
        else (sr.AdjSeg('R1', 'Po1'), sr.AdjSeg('R2', 'eth3'), sr.TermSeg('R4'))
    )
    policy = sr.SrPolicy(
        STATIC,
        10,
        to_int(f'2001:db8::{terminal[1:]}')[0],
        candidate_paths=(sr.CandidatePath(200, (sr.SegmentList(segments, 1),)),),
    )
    routers['R1'].policy_client().add(policy)
    routers['R1'].add_route(
        '10.0.0.4/32',
        [Nexthop(policy=sr.PolicyRef(*policy.key))],
        distance=0,
        distinguisher=('sr',),
    )
    routers['R2'].add_route('10.0.0.4/32', [('Po1', '10.1.12.0')], distance=0)
    net.add_demand('d', 'R1', '10.0.0.4', 100e6)
    sim = Simulation(Environment(), net)
    sim.run_until(1)
    report = sim.timeline.snapshot_at(0.5).placement
    capture = sim.timeline.forwarding_at(0.5)
    if terminal == 'R2':
        assert report.dropped_by_reason[fw.LOOP] == 100e6
        assert (capture.snapshot, capture.reason) == (None, 'loop')
        sim.at(1.5, lambda: net.remove_demand('d'))
        sim.run_until(2)
        assert sim.timeline.forwarding_at(2).reason == 'loop'
    else:
        # The first outer hop is still R2, but the inner route there is not used.
        assert report.demands['d'].delivered == 100e6
        assert capture.reason is None


def test_capture_detects_unentered_port_channel_cycle():
    net, routers = build_diamond(min_links=2)
    routers['R1'].add_route('203.0.113.0/24', [('Po1', '10.1.12.1')])
    routers['R2'].add_route('203.0.113.0/24', [('Po1', '10.1.12.0')])
    sim = Simulation(Environment(), net)
    assert sim.timeline.forwarding_at(0).reason == 'loop'
    sim.at(1, lambda: routers['R2'].add_route('203.0.113.0/24', ['blackhole']))
    sim.run_until(2)
    assert sim.timeline.forwarding_at(2).reason is None


def test_bundle_peer_address_change_invalidates_connected_fluid_walk():
    net = Network(q=G)
    a, b = net.add_device('A'), net.add_device('B')
    with net.batch():
        net.add_lag(
            a,
            'po',
            ['m1', 'm2'],
            b,
            'po',
            ['m1', 'm2'],
            ipv4=('10.1.0.1/29', '10.1.0.2/29'),
        )
        net.add_demand('d', 'A', '10.1.0.3', 2 * G)
    net.converge()
    assert net.placement.demands['d'].drops == ((fw.ADJ_UNRESOLVED, 'A', 2 * G),)
    b.interface('po').configure(ipv4=['10.1.0.2/29', '10.1.0.3/29'])
    net.converge()
    assert net.placement.demands['d'].delivered == 2 * G
    assert net.placement.demands['d'].drops == ()


@pytest.mark.parametrize('capacity, delivered', [(1, G), (2.5, 2 * G), (0.75, None)])
def test_native_capacity_rounds_down_and_refuses_a_positive_sub_unit(
    capacity, delivered
):
    net, _, _, _ = topology(('AB',), capacity=capacity, q=G)
    net.add_demand('d', 'A', ip('B'), 3 * G)
    if delivered is None:
        with pytest.raises(
            ValueError,
            match=r'link A:ethB--B:ethA: positive capacity 750000000\.0 is below '
            r'one unit of the quantum 1000000000',
        ):
            net.converge()
    else:
        net.converge()
        assert net.placement.demands['d'].delivered == delivered


def test_zero_capacity_of_an_unavailable_direction_is_not_refused():
    net, _, links, _ = topology(('AB',), capacity=1, q=G)
    net.add_demand('d', 'A', ip('B'), G)
    links['AB'].configure(capacity=0)
    net.converge()
    assert net.placement.demands['d'].delivered == 0
    links['AB'].configure(capacity=None)
    links['AB'].fail()
    net.converge()
    edge = links['AB'].edge('A')
    assert net.placement.capacity[edge] == 0


def two_rate_network(rates, *, q, capacity):
    net = Network(q=q)
    with net.batch():
        a, b = net.add_device('a'), net.add_device('b')
        a.add_loopback('lo', ipv4=['10.0.0.1/32'])
        b.add_loopback('lo', ipv4=['10.0.0.2/32'])
        net.add_p2p(a, 'e', b, 'e', unnumbered=True, speed=capacity)
        a.add_route('10.0.0.2/32', ['e'])
        for i, rate in enumerate(rates):
            net.add_demand(f'd{i:04}', 'a', '10.0.0.2', rate)
    return net


@pytest.mark.parametrize(
    'rate, speed, units, capacity',
    [(Fraction(1, 10), 1, 1, 1.0), (Fraction(1, 4), Fraction(3, 10), 3, 0.3)],
)
def test_exact_rates_and_speeds_are_counted_without_float_rounding(
    rate, speed, units, capacity
):
    # At a step of 1/10, 1/10 is one unit and 1/4 needs three; 3/10 holds three.
    q = Fraction(1, 10)
    net = two_rate_network((rate,), q=q, capacity=speed)
    net.converge()
    report = net.place()
    result = report.demands['d0000']
    assert net.state.demands['d0000'].rate == rate
    assert (result.offered, result.delivered) == (float(units * q), float(units * q))
    assert list(report.capacity) == [capacity, capacity]


@pytest.mark.parametrize(
    'address, prefix, shared, excused',
    [
        ('192.0.2.1', '192.0.2.1/32', False, True),
        ('2001:db8::1', '2001:db8::1/128', False, True),
        ('192.0.2.1', '192.0.2.1/32', True, False),
        ('192.0.2.0', '192.0.2.0/24', False, False),
    ],
)
def test_receive_host_route_can_own_a_demand_destination(
    address, prefix, shared, excused
):
    net, devices, _, _ = topology(DIAMOND)
    devices['D'].add_route(prefix, ['receive'])
    if shared:
        devices['C'].add_route(prefix, ['receive'])
    net.add_demand('d', 'A', address, G)
    devices['D'].configure(enabled=False)
    net.converge()
    assert net.placement.demands['d'].excused == (G if excused else 0)


@pytest.mark.parametrize('middle', ['M', 'V'])
@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('offer, capacity', [(2, 100), (160, 50)])
def test_arrivals_split_independently_inside_a_loop(middle, reverse, offer, capacity):
    def renamed(text):
        return text.replace('M', middle)

    edges = ('SU', 'SM', 'UM', 'UE', 'MD', 'ET', 'DT')
    net, routers, links, peer = topology(
        tuple(map(renamed, reversed(edges) if reverse else edges)),
        oracle=False,
        capacity=1000,
    )
    links[renamed('UM')].configure(capacity=capacity * G)
    with net.batch():
        for node, hops in [
            ('S', 'UM'),
            ('U', 'EM'),
            ('M', 'UD'),
            ('E', 'T'),
            ('D', 'T'),
        ]:
            router = renamed(node)
            routers[router].add_route(
                f'{ip("T")}/32',
                [
                    Nexthop(
                        f'eth{hop}',
                        to_int(peer[router, hop])[0],
                        AddressFamily.IPV4,
                        weight=2 if node == 'M' and hop == 'U' else 1,
                    )
                    for hop in renamed(hops)
                ],
            )
        net.add_demand('d', 'S', ip('T'), offer * G)
    if capacity == 50:
        with pytest.raises(
            ValueError, match='different whole-unit divisions give different results'
        ):
            net.converge()
    else:
        net.converge()
        # Two one-unit histories meet at U. Each rounds toward E.
        assert net.placement.demands['d'].delivered == 2 * G
        assert net.placement.demands['d'].drops == ()
        assert net.placement.carried[links['UE'].edge('U')] == 2 * G
