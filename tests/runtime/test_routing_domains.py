"""Routing eligibility is per leaf, but time and link capacity are shared."""

import pytest

from netlab_sim._base.core import Environment
from netlab_sim._model.domains import RoutingDomain
from netlab_sim._model.flows import FLUID, HASH
from netlab_sim._model.igp import oracle_igp
from netlab_sim._model.network import Network
from netlab_sim._model.packets import PacketTemplate
from netlab_sim._runtime import Simulation
from netlab_sim._runtime.timeline import FibEvent

G = 10**9


def ip(node):
    return f'10.0.0.{ord(node) - 64}'


def network(domains, edges, demands, *, fib=None):
    net = Network(routing_domains=domains, q=G)
    ports, links = {}, {}
    with net.batch():
        for node in sorted(set(''.join(edge for edge, _, _ in edges))):
            router = net.add_device(node, fib_update_time=(fib or {}).get(node, 0))
            router.add_loopback('lo0', ipv4=[f'{ip(node)}/32'])
        for edge, capacity, metric in edges:
            a, b = edge
            links[edge] = net.add_p2p(
                net.device(a),
                f'eth{b}',
                net.device(b),
                f'eth{a}',
                speed=capacity * G,
                metric=metric,
                unnumbered=True,
            )
            ports[edge] = (
                net.device(a).interface(f'eth{b}'),
                net.device(b).interface(f'eth{a}'),
            )
        net.add_source(oracle_igp)
        for name, a, b, mode in demands:
            net.add_demand(name, a, ip(b), 10 * G, mode=mode)
    return net, ports, links


def loads(report, links):
    return {
        edge: tuple(report.carried[link.edge(sender)] / G for sender in edge)
        for edge, link in links.items()
    }


@pytest.mark.parametrize('mode', [FLUID, HASH])
@pytest.mark.parametrize('transit', ['omitted', False, True])
def test_transit_triangle(transit, mode):
    # AX and XB each have capacity 10 and cost 1. AB is a longer path with
    # capacity 4, so only 4 of the offered 10 can pass when X is barred.
    middle = (
        RoutingDomain('middle', ('X',))
        if transit == 'omitted'
        else RoutingDomain('middle', ('X',), transit=transit)
    )
    net, _, links = network(
        (RoutingDomain('left', ('A',)), middle, RoutingDomain('right', ('B',))),
        (('AX', 10, 1), ('XB', 10, 1), ('AB', 4, 10)),
        [('d', 'A', 'B', mode)],
    )
    sim = Simulation(Environment(), net)
    sim.at(1, links['AB'].fail)
    sim.at(2, links['AB'].restore)
    sim.run_until(3)
    delivery = [10, 10, 10] if transit is True else [4, 0, 4]
    for time, expected in enumerate(delivery):
        report = sim.timeline.snapshot_at(time).placement
        assert report.demands['d'].delivered / G == expected
        assert report.demands['d'].lost / G == 10 - expected
        assert loads(report, links) == (
            {'AX': (10, 0), 'XB': (10, 0), 'AB': (0, 0)}
            if transit is True
            else {'AX': (0, 0), 'XB': (0, 0), 'AB': (expected, 0)}
        )


def test_two_sources_use_different_tables_at_the_same_router_for_the_same_address():
    net, _, links = network(
        (RoutingDomain('middle', ('S', 'X')),),
        (('AR', 20, 1), ('SR', 10, 1), ('RX', 20, 1), ('XB', 10, 1), ('RB', 4, 10)),
        [
            ('across', 'A', 'B', FLUID),
            ('own-source', 'S', 'B', FLUID),
            ('own-destination', 'A', 'X', FLUID),
        ],
    )
    # A and S both reach R. For A→B, R takes its direct link. For S→B,
    # R can take the shorter path through X, which shares S's domain.
    # A→X opens the same domain through its destination instead.
    net.converge()
    report = net.placement
    assert {d: row.delivered / G for d, row in report.demands.items()} == {
        'across': 4,
        'own-source': 10,
        'own-destination': 10,
    }
    assert loads(report, links) == {
        'AR': (20, 0),
        'SR': (10, 0),
        'RX': (20, 0),
        'XB': (10, 0),
        'RB': (4, 0),
    }
    fork = net.fork()
    fork.remove_demand('across')
    fork.converge()
    installed = net.state.devices['R'].scoped_fibs
    assert installed is not None
    # Removing traffic leaves the configured endpoints' tables installed.
    assert fork.state.devices['R'].scoped_fibs is installed


@pytest.mark.parametrize('open_domain', [False, True])
def test_overlapping_membership_can_open_another_domains_router(open_domain):
    net, _, links = network(
        (
            RoutingDomain('closed', ('X',), spf_delay=0.25),
            RoutingDomain('other', ('X',), transit=open_domain, spf_delay=0.25),
        ),
        (('AX', 10, 1), ('XB', 10, 1), ('AB', 4, 10)),
        [('d', 'A', 'B', FLUID)],
    )
    net.converge()
    assert net.placement.demands['d'].delivered / G == (10 if open_domain else 4)
    assert loads(net.placement, links) == (
        {'AX': (10, 0), 'XB': (10, 0), 'AB': (0, 0)}
        if open_domain
        else {'AX': (0, 0), 'XB': (0, 0), 'AB': (4, 0)}
    )


def test_overlapping_delays_are_refused_with_both_domains_and_router():
    with pytest.raises(ValueError) as error:
        Network(
            routing_domains=(
                RoutingDomain('fast', ('X',), spf_delay=0.125),
                RoutingDomain('slow', ('X',), spf_delay=0.5),
            )
        )
    assert str(error.value) == (
        "router 'X' has conflicting spf_delay in routing domains 'fast' (0.125) and 'slow' (0.5)"
    )


def test_report_and_fib_at_transit_router_use_its_local_delay():
    net, ports, links = network(
        (
            RoutingDomain('left', ('A',), spf_delay=0.125),
            RoutingDomain('middle', ('X',), transit=True, spf_delay=0.5),
            RoutingDomain('blocked', ('Z',)),
        ),
        (
            ('AX', 10, 1),
            ('XB', 10, 1),
            ('XY', 10, 2),
            ('YB', 10, 1),
            ('XZ', 10, 1),
            ('ZB', 10, 1),
        ),
        [('d', 'A', 'B', FLUID)],
        fib={'X': 0.25},
    )
    ports['XB'][0].configure(carrier_delay_down=0.125)
    ports['XB'][1].configure(carrier_delay_down=0.0625)
    sim = Simulation(Environment(), net)
    sim.at(1, links['XB'].fail)
    sim.run_until(2)

    # B reports first, before X detects. A keeps sending to X. Only X's
    # installation can move the offer to Y. The shorter path via Z is barred.
    updates = [
        (event.time, event.nexthops)
        for event in sim.timeline.select(kind=FibEvent, since=1)
        if event.device == 'X'
        and event.prefix == f'{ip("B")}/32'
        and event.barred_routers == ('Z',)
    ]
    assert updates == [(1.8125, ('ethY',))]
    series = sim.timeline.delivered_series('d')
    assert [(t, r / G) for t, r in series] == [
        (0, 10),
        (1, 0),
        (1.125, 0),
        (1.8125, 10),
    ]
    loss = sum(
        (10 - r / G) * (right - left)
        for (left, r), right in zip(
            series, [*(t for t, _ in series[1:]), 2], strict=True
        )
    )
    assert loss == 8.125
    assert loads(net.placement, links) == {
        'AX': (10, 0),
        'XB': (0, 0),
        'XY': (10, 0),
        'YB': (10, 0),
        'XZ': (0, 0),
        'ZB': (0, 0),
    }


def test_scoped_fib_installs_newest_ready_table_at_original_deadline():
    net, _, links = network(
        (
            RoutingDomain('transit', ('X',), transit=True, spf_delay=0.125),
            RoutingDomain('closed', ('Z',)),
        ),
        (
            ('AX', 10, 1),
            ('XB', 10, 3),
            ('XY', 10, 3),
            ('YB', 10, 1),
            ('XW', 10, 4),
            ('WB', 10, 1),
            ('XZ', 10, 1),
            ('ZB', 10, 1),
        ),
        [('d', 'A', 'B', FLUID)],
        fib={'X': 0.25},
    )
    sim = Simulation(Environment(), net)
    sim.at(1, links['XB'].fail)
    sim.at(1.1875, links['XY'].fail)
    sim.run_until(2)

    # First SPF at 1.125 switches the ready scoped route to Y, second SPF
    # at 1.3125 switches it to W. Only W installs, at 1.125 + 0.25.
    updates = [
        (event.time, event.nexthops, event.barred_routers)
        for event in sim.timeline.select(kind=FibEvent, since=1)
        if event.device == 'X' and event.prefix == f'{ip("B")}/32'
    ]
    assert updates == [(1.375, ('ethW',), ('Z',))]
    assert net.placement.demands['d'].delivered / G == 10
    assert loads(net.placement, links) == {
        'AX': (10, 0),
        'XB': (0, 0),
        'XY': (0, 0),
        'YB': (0, 0),
        'XW': (10, 0),
        'WB': (10, 0),
        'XZ': (0, 0),
        'ZB': (0, 0),
    }


@pytest.mark.parametrize('rate', [0, 10 * G])
def test_forwarding_capture_refuses_a_cycle_in_a_scoped_table(rate):
    net, _, links = network(
        (
            RoutingDomain('left', ('A',), spf_delay=0.25),
            RoutingDomain('closed', ('X',)),
        ),
        (
            ('AB', 10, 1),
            ('BD', 10, 1),
            ('AC', 10, 1),
            ('CD', 10, 4),
            ('AX', 10, 1),
            ('BX', 10, 1),
            ('XD', 10, 1),
        ),
        [],
    )
    net.add_demand('d', 'A', ip('D'), rate)
    sim = Simulation(Environment(), net)
    sim.at(1, links['BD'].fail)
    sim.run_until(2)

    # B switches to A immediately, but A still uses B in the restricted table.
    # The unrestricted continuation via X never turns back to A or B.
    assert sim.timeline.forwarding_at(0).reason is None
    assert sim.timeline.forwarding_at(1).reason == 'loop'
    assert sim.timeline.forwarding_at(1.25).reason is None
    if rate:
        assert sim.timeline.delivered_series('d') == [(0, rate), (1, 0), (1.25, rate)]
    else:
        assert sim.timeline.snapshot_at(1).placement.demands['d'].delivered == 0


@pytest.mark.parametrize('warm', [False, True])
def test_new_scoped_demand_uses_installed_forwarding_immediately(warm):
    net, _, links = network(
        (
            RoutingDomain('left', ('A', 'S'), spf_delay=0.125),
            RoutingDomain('closed', ('X',)),
        ),
        (('AX', 10, 1), ('XB', 10, 1), ('AB', 10, 10), ('SC', 10, 1)),
        [('warm', 'S', 'C', FLUID)] if warm else [],
        fib={'A': 0.25},
    )
    sim = Simulation(Environment(), net)
    installed = net.state.devices['A'].scoped_fibs
    assert installed is not None
    sim.at(1, lambda: net.add_demand('d', 'A', ip('B'), 10 * G))
    sim.run_until(2)

    # The restricted route is installed before the offer, regardless of earlier traffic.
    assert sim.timeline.delivered_series('d') == [(1, 10 * G)]
    assert loads(net.placement, links) == {
        'AX': (0, 0),
        'XB': (0, 0),
        'AB': (10, 0),
        'SC': (10 if warm else 0, 0),
    }
    assert net.state.devices['A'].scoped_fibs is installed
    assert not list(sim.timeline.select(kind=FibEvent, since=1))


@pytest.mark.parametrize('traffic', [False, True])
def test_disconnected_traffic_does_not_start_the_failure_spf_timer(traffic):
    net, _, links = network(
        (
            RoutingDomain('left', ('A', 'X'), spf_delay=0.5),
            RoutingDomain('island', ('S', 'C'), transit=True),
        ),
        (('AX', 20, 1), ('XB', 20, 1), ('AB', 20, 10), ('SC', 20, 1)),
        [('main', 'A', 'B', FLUID)],
    )
    sim = Simulation(Environment(), net)
    if traffic:
        sim.at(1, lambda: net.add_demand('other', 'S', ip('C'), G))
        sim.at(1.125, lambda: net.add_demand('other', 'S', ip('C'), 2 * G))
        sim.at(1.5, lambda: net.remove_demand('other'))
    sim.at(1.25, links['AX'].fail)
    sim.run_until(2)

    changes = [
        (event.time, event.nexthops)
        for event in sim.timeline.select(kind=FibEvent, since=1)
        if event.device == 'A'
        and event.prefix == f'{ip("B")}/32'
        and not event.barred_routers
    ]
    assert changes == [(1.75, ('ethB',))]
    assert [
        sim.timeline.snapshot_at(t).placement.demands['main'].delivered / G
        for t in (1.125, 1.25, 1.5, 1.75)
    ] == [10, 0, 0, 10]
    series = sim.timeline.delivered_series('main')
    loss = sum(
        (10 - rate / G) * (right - left)
        for (left, rate), right in zip(
            series, [*(t for t, _ in series[1:]), 2], strict=True
        )
    )
    assert loss == 5


def test_host_ownership_change_prepares_the_new_scope_without_traffic():
    net, _, links = network(
        (
            RoutingDomain('origin', ('S',), spf_delay=0.125),
            RoutingDomain('left', ('B', 'X')),
            RoutingDomain('right', ('C', 'Y')),
            RoutingDomain('closed', ('Z',)),
        ),
        (
            ('SX', 10, 1),
            ('XY', 10, 1),
            ('YB', 10, 1),
            ('SB', 4, 10),
            ('SZ', 10, 1),
            ('ZB', 10, 1),
            ('CT', 10, 1),
        ),
        [],
        fib={'S': 0.25},
    )
    net.device('C').interface('lo0').configure(ipv4=[f'{ip("C")}/24'])
    sim = Simulation(Environment(), net)
    scoped = (('Z',), 4)
    assert scoped not in net.state.devices['S'].scoped_fibs
    # C's advertised subnet stays the same, but its additional ownership of
    # B's host opens Y for S→B. Z is still barred despite the cheaper path.
    sim.at(
        1,
        lambda: net.device('C')
        .interface('lo0')
        .configure(ipv4=[f'{ip("C")}/24', f'{ip("B")}/24']),
    )
    sim.at(2, lambda: net.add_demand('d', 'S', ip('B'), 10 * G))
    sim.run_until(3)

    assert scoped not in sim.timeline.snapshot_at(1).devices['S'].scoped_fibs
    assert scoped in sim.timeline.snapshot_at(1.375).devices['S'].scoped_fibs
    assert sim.timeline.delivered_series('d') == [(2, 10 * G)]
    assert loads(net.placement, links) == {
        'SX': (10, 0),
        'XY': (10, 0),
        'YB': (10, 0),
        'SB': (0, 0),
        'SZ': (0, 0),
        'ZB': (0, 0),
        'CT': (0, 0),
    }


@pytest.mark.parametrize('mode', [FLUID, HASH], ids=['fluid', 'hash'])
@pytest.mark.parametrize(
    'existing_table', [False, True], ids=['new-table', 'existing-table']
)
@pytest.mark.parametrize('delayed', [False, True], ids=['zero-delay', 'delayed'])
def test_new_owner_selects_forwarding_only_at_install(mode, existing_table, delayed):
    delay = 0.125 if delayed else 0
    if existing_table:
        # C's ownership opens the only barred domain. The unrestricted path
        # through X already exists, but S must not select it early.
        domains = (
            RoutingDomain('origin', ('S',), transit=True, spf_delay=delay),
            RoutingDomain('middle', ('X', 'C')),
        )
        edges = (('SX', 10, 1), ('XB', 10, 1), ('SB', 4, 10), ('SC', 10, 50))
        new_path = ('SX', 'XB')
    else:
        # C opens Y, but Z must stay barred. The newly selected table did
        # not exist at all before C became an owner of B's address.
        domains = (
            RoutingDomain('origin', ('S',), spf_delay=delay),
            RoutingDomain('left', ('B', 'X')),
            RoutingDomain('right', ('C', 'Y')),
            RoutingDomain('closed', ('Z',)),
        )
        edges = (
            ('SX', 10, 1),
            ('XY', 10, 1),
            ('YB', 10, 1),
            ('SB', 4, 10),
            ('SZ', 10, 1),
            ('ZB', 10, 1),
            ('SC', 10, 50),
        )
        new_path = ('SX', 'XY', 'YB')
    net, _, links = network(
        domains, edges, [('d', 'S', 'B', mode)], fib={'S': 0.25 if delayed else 0}
    )
    sim = Simulation(Environment(), net)
    sim.at(
        1,
        lambda: net.device('C')
        .interface('lo0')
        .configure(ipv4=[f'{ip("C")}/32', f'{ip("B")}/32']),
    )
    sim.run_until(2)

    install = 1.375 if delayed else 1
    initial = sim.timeline.snapshot_at(0).devices['S'].installed_eligibility
    for time in (0, 1, 1.125, 1.25, 1.375, 2):
        root = sim.timeline.snapshot_at(time)
        old = time < install
        assert (root.devices['S'].installed_eligibility is initial) == old
        assert root.placement.demands['d'].delivered / G == (4 if old else 10)
        expected = dict.fromkeys(links, (0, 0))
        if old:
            expected['SB'] = (4, 0)
        else:
            expected.update(dict.fromkeys(new_path, (10, 0)))
        assert loads(root.placement, links) == expected


def test_transit_router_selects_its_own_installed_binding_even_when_tables_do_not_change():
    net, _, links = network(
        (
            RoutingDomain('transit', ('R',), transit=True, spf_delay=0.125),
            RoutingDomain('middle', ('X', 'C')),
        ),
        (('SR', 10, 1), ('RX', 10, 1), ('XB', 10, 1), ('RB', 4, 10), ('RC', 10, 50)),
        [('d', 'S', 'B', FLUID)],
        fib={'R': 0.25},
    )
    net.device('C').interface('lo0').configure(ipv4=[f'{ip("C")}/24'])
    sim = Simulation(Environment(), net)
    # C's advertised prefix is unchanged, and both tables at R are already
    # installed. Only R's binding to the permitted table needs to change.
    sim.at(
        1,
        lambda: net.device('C')
        .interface('lo0')
        .configure(ipv4=[f'{ip("C")}/24', f'{ip("B")}/24']),
    )
    sim.run_until(2)
    before = sim.timeline.snapshot_at(0).devices['R']
    during = sim.timeline.snapshot_at(1)
    after = sim.timeline.snapshot_at(1.375)
    assert (
        during.devices['S'].installed_eligibility
        is not sim.timeline.snapshot_at(0).devices['S'].installed_eligibility
    )
    assert during.devices['R'].installed_eligibility is before.installed_eligibility
    assert after.devices['R'].installed_eligibility is not before.installed_eligibility
    assert after.devices['R'].fibs is before.fibs
    assert after.devices['R'].scoped_fibs is before.scoped_fibs
    assert sim.timeline.delivered_series('d') == [(0, 4 * G), (1.375, 10 * G)]
    assert loads(after.placement, links) == {
        'SR': (10, 0),
        'RX': (10, 0),
        'XB': (10, 0),
        'RB': (0, 0),
        'RC': (0, 0),
    }


@pytest.mark.parametrize('rate', [0, 10 * G])
def test_forwarding_capture_checks_a_loop_between_different_installed_bindings(rate):
    net, _, _ = network(
        (
            RoutingDomain('source', ('S',), transit=True, spf_delay=0.125),
            RoutingDomain('closed', ('X', 'C')),
        ),
        (('SR', 10, 1), ('RB', 10, 5), ('SX', 10, 1), ('XB', 10, 1), ('SC', 10, 50)),
        [],
        fib={'S': 0.25},
    )
    net.add_demand('d', 'S', ip('B'), rate)
    sim = Simulation(Environment(), net)
    sim.at(
        1,
        lambda: net.device('C')
        .interface('lo0')
        .configure(ipv4=[f'{ip("C")}/32', f'{ip("B")}/32']),
    )
    sim.run_until(2)

    # S picks R from the old binding, while R picks S to reach B via X.
    # Neither single-mask table has a cycle. The selected combination does.
    assert [sim.timeline.forwarding_at(t).reason for t in (0, 1, 1.375)] == [
        None,
        'loop',
        None,
    ]
    if rate:
        assert sim.timeline.delivered_series('d') == [(0, rate), (1, 0), (1.375, rate)]


def test_ipv6_template_uses_its_own_destination_for_eligibility():
    net, _, links = network(
        (RoutingDomain('closed', ('X',)),),
        (('AX', 10, 1), ('XB', 10, 1), ('AB', 4, 10)),
        [],
    )
    for node in 'ABX':
        net.device(node).add_loopback('lo6', ipv6=[f'2001:db8::{ord(node) - 64}/128'])
    # The base destination is X. The effective IPv6 destination is B;
    # X is neither end of this flow and must be barred.
    template = PacketTemplate(
        6,
        int('20010db8000000000000000000000001', 16),
        int('20010db8000000000000000000000002', 16),
    )
    net.add_demand('d', 'A', ip('X'), 10 * G, template=template)
    net.converge()
    assert net.placement.demands['d'].delivered / G == 4
    assert loads(net.placement, links) == {'AX': (0, 0), 'XB': (0, 0), 'AB': (4, 0)}
