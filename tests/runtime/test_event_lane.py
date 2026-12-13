"""Timed network effects through the native API."""

import math

import pytest

from netlab_sim._core import Environment
from netlab_sim._model.addressing import AddressFamily, to_int
from netlab_sim._model.igp import oracle_igp, shortest_path_routes
from netlab_sim._model.network import Network
from netlab_sim._runtime import (
    Drain,
    DrainEvent,
    FailureSet,
    FaultEvent,
    Limit,
    Plan,
    Schedule,
    Simulation,
    Work,
)
from netlab_sim._runtime.maintenance import GateVerdict
from netlab_sim._runtime.timeline import FibEvent, LinkStateEvent
from netlab_sim._study import Study
from tests.runtime.test_timers import build, lost_gb

G = 10**9


def pair(*, bundle=False):
    net = Network()
    a, b = net.add_device('A'), net.add_device('B')
    b.add_loopback('lo', ipv4=['10.0.0.2/32'])
    if bundle:
        names = ('m1', 'm2', 'm3')
        _, _, wires = net.add_lag(
            a, 'po', names, b, 'po', names, speed=25 * G, unnumbered=True
        )
    else:
        wires = [net.add_p2p(a, 'eth', b, 'eth', unnumbered=True)]
    net.add_source(oracle_igp)
    net.add_demand('d', 'A', '10.0.0.2', (50 if bundle else 5) * G)
    return net, tuple(wire.id for wire in wires)


@pytest.mark.parametrize(('bundle', 'rate', 'loss'), [(False, 0, 100), (True, 25, 500)])
def test_module_fault_intervals_keep_cause_and_only_fail_its_circuits(
    bundle, rate, loss
):
    net, wires = pair(bundle=bundle)
    target = (('risk_group', 'carrier-P'),) if bundle else (('link', wires[0]),)
    groups = (
        {'carrier-P': tuple(('link', wire) for wire in wires[:2])} if bundle else {}
    )
    schedule = Schedule(FaultEvent(target, t, 10) for t in (100, 210))
    net.netlab_sim_risk_groups = groups
    result = Study(net).process(schedule, 250)
    assert result.sim['loss_integral'] / G == pytest.approx(loss)

    sim = Simulation(Environment(), net)
    registry = sim.failures(schedule, risk_groups=groups)
    sim.run_until(250)
    assert registry.trace == list(schedule)
    series = dict(sim.timeline.delivered_series('d'))
    assert {t: series[t] / G for t in (100, 210)} == pytest.approx(
        {100: rate, 210: rate}
    )
    normal = 50 if bundle else 5
    assert {t: series[t] / G for t in (110, 220)} == pytest.approx(
        {110: normal, 220: normal}
    )
    if bundle:
        assert not sim.timeline.select(kind=FibEvent, since=100)
        assert {e.link for e in sim.timeline.select(kind=LinkStateEvent)} == set(
            wires[:2]
        )


def test_empty_fault_produces_no_physical_transition():
    net, (wire,) = pair()
    sim = Simulation(Environment(), net)
    registry = sim.failures(Schedule([FaultEvent((('link', wire),), 1, 0)]))
    sim.run_until(2)
    assert not sim.timeline.select(kind=LinkStateEvent)
    assert not registry.counts


def test_zero_duration_drop_is_validated_but_does_not_register_an_episode():
    sim, _ = build()
    b = ('device', 'B')
    empty = FaultEvent((b,), 0, 0, effect='drop')
    with pytest.raises(ValueError, match=r'missing-fact.*mitigation_time.*B'):
        sim.failures(Schedule([empty]))
    registry = sim.failures(Schedule([empty], mitigation_time={b: 'never'}))
    assert registry.trace == []
    real = FaultEvent((b,), 1, 4, effect='drop')
    sim.failures(Schedule([real], mitigation_time={b: 2}, drain={b: 'exclude'}))
    sim.run_until(3)
    assert registry.trace == [real]
    assert sim.network.device('B').node.config.excluded


@pytest.mark.parametrize(
    ('target', 'monitor', 'duration', 'loss', 'reroute'),
    [
        ('B', 30, None, 150, 30.2),
        ('BD', 30, None, 151, 30.2),
        ('BD', 3, None, 16, 3.2),
        ('B', 'never', None, 300, None),
        ('B', 3, 2, 10, None),
    ],
)
def test_drop_keeps_routing_up_until_mitigation(
    target, monitor, duration, loss, reroute
):
    sim, links = build()
    element = ('device', target) if target == 'B' else ('link', links[target].id)
    schedule = Schedule(
        [FaultEvent((element,), 0, duration, effect='drop')],
        mitigation_time={element: monitor},
        drain={element: 'exclude'},
    )
    result = Study(sim.network).process(schedule, 60)
    assert result.sim['loss_integral'] / G == pytest.approx(loss)
    assert result.sim['fault_events'] == 1
    sim.failures(schedule)
    sim.run_until(60)
    assert sim.network.device('B').enabled
    assert not sim.timeline.select(kind=LinkStateEvent)
    installed = [
        e.time
        for e in sim.timeline.select(kind=FibEvent, device='A')
        if e.prefix == '10.0.0.4/32' and e.nexthops == ('ethC',)
    ]
    assert installed == pytest.approx([] if reroute is None else [reroute])


def test_drop_names_missing_monitor_or_missing_policy_before_scheduling():
    sim, _ = build()
    element = ('device', 'B')
    events = [FaultEvent((element,), 1, effect='drop')]
    with pytest.raises(ValueError, match=r'missing-fact.*mitigation_time.*B'):
        sim.failures(Schedule(events))
    with pytest.raises(ValueError, match=r'no-drain-policy.*B'):
        sim.failures(Schedule(events, mitigation_time={element: 1}))
    sim.run_until(2)
    assert not sim.timeline.select(kind=FibEvent, since=1)
    assert dict(sim.timeline.delivered_series('d'))[0] == pytest.approx(10 * G)


def test_dropped_node_discards_traffic_addressed_to_its_loopback():
    sim, _ = build()
    sim.network.add_demand('own', 'B', '10.0.0.4', 2 * G)
    sim.network.add_demand('to-b', 'A', '10.0.0.2', G)
    b = ('device', 'B')
    schedule = Schedule(
        [FaultEvent((b,), 0, 10, effect='drop')], mitigation_time={b: 'never'}
    )
    row = Study(sim.network).process(schedule, 10).sim
    assert {name: d['loss_integral'] / G for name, d in row['per_demand'].items()} == (
        pytest.approx({'d': 50, 'own': 20, 'to-b': 10})
    )


def test_abutting_drops_share_a_monitor_and_drain_only_the_dropped_direction():
    net, (wire,) = pair()
    net.device('A').add_loopback('lo', ipv4=['10.0.0.1/32'])
    net.add_demand('return', 'B', '10.0.0.1', 5 * G)
    sim = Simulation(Environment(), net)
    direction = ('direction', wire, 'A')
    sim.failures(
        Schedule(
            [FaultEvent((direction,), t, 2, 'drop') for t in (1, 3)],
            mitigation_time={direction: 3},
            drain={direction: 'exclude'},
        )
    )
    sim.run_until(3)
    assert not net.link(wire).node.config.excluded
    assert net.placement.demands['d'].delivered == 0
    sim.run_until(4)
    assert net.link(wire).node.config.excluded == 1
    assert net.placement.demands['return'].delivered == pytest.approx(5 * G)
    sim.run_until(5)
    assert not net.link(wire).node.config.excluded
    assert net.placement.demands['d'].delivered == pytest.approx(5 * G)
    assert not sim.timeline.select(kind=LinkStateEvent)


def test_hard_node_drain_immediately_removes_transit_and_own_traffic():
    sim, links = build()
    net = sim.network
    net.add_demand('own', 'B', '10.0.0.4', 2 * G)
    sim.settle()
    sim.drains([DrainEvent(Drain(('device', 'B')), 1, 60)])
    sim.run_until(1)
    assert net.device('B').enabled
    assert net.device('B').interface('ethD').node.oper.carrier_effective
    assert net.placement.demands['own'].delivered == 0
    assert net.placement.demands['d'].delivered == pytest.approx(10 * G)
    assert net.placement.carried[links['AB'].edge('A')] == 0
    sim.run_until(61)
    assert net.placement.demands['own'].delivered == 0
    sim.run_until(62)
    series = dict(sim.timeline.delivered_series('own'))
    assert series[1] == 0
    assert sum(
        (2 - rate / G) * (min(right, 61) - max(left, 1))
        for (left, rate), right in zip(series.items(), tuple(series)[1:], strict=False)
        if right > 1 and left < 61
    ) == pytest.approx(120)
    assert sim.network.placement.demands['own'].delivered == pytest.approx(2 * G)
    assert 2 * (min(t for t, rate in series.items() if t > 1 and rate > 0) - 1) == (
        pytest.approx(120.4)  # 120 during the drain and 0.4 before B reinstalls.
    )
    assert lost_gb(sim, 10, 61) == pytest.approx(0)
    assert not sim.timeline.select(kind=LinkStateEvent)


def test_hard_link_drain_withdraws_only_member_before_upstream_fib():
    sim, links = build()
    sim.drains([DrainEvent(Drain(('link', links['BD'].id)), 1)])
    sim.run_until(1)
    assert sim.network.device('B').interface('ethD').node.oper.carrier_effective
    assert sim.network.placement.demands['d'].delivered == pytest.approx(5 * G)
    sim.run_until(2)
    assert lost_gb(sim, 10) == pytest.approx(1)
    assert not sim.timeline.select(kind=LinkStateEvent)


def route_to(net, source, address):
    return next(
        row
        for row in shortest_path_routes(net.state, source, AddressFamily.IPV4)
        if row.prefix == (to_int(address)[0], 32)
    )


def test_metric_drain_changes_outgoing_advertisement_and_own_loopback_only():
    sim, _ = build()
    net = sim.network
    sim.drains([DrainEvent(Drain(('device', 'B'), 'metric', 99), 1, 1)])
    sim.run_until(1)
    assert route_to(net, 'B', '10.0.0.1').metric == 100
    assert route_to(net, 'A', '10.0.0.2').metric == 100
    assert net.device('A').interface('ethB').node.config.metric == 1
    assert net.device('B').interface('ethA').node.config.metric == 1
    assert route_to(net, 'A', '10.0.0.4').metric == 2
    sim.run_until(2)
    assert route_to(net, 'A', '10.0.0.2').metric == 1
    assert route_to(net, 'B', '10.0.0.1').metric == 1


def test_link_and_direction_drains_raise_each_direction_only_once():
    sim, links = build(('BD',), source='B')
    wire = links['BD'].id
    sim.drains(
        [
            DrainEvent(Drain(('link', wire), 'metric', 50), 0, 60),
            DrainEvent(Drain(('direction', wire, 'B'), 'metric', 50), 0, 60),
        ]
    )
    sim.run_until(0)
    assert route_to(sim.network, 'B', '10.0.0.4').metric == 51
    assert route_to(sim.network, 'D', '10.0.0.2').metric == 51


def test_overlapping_link_metric_drains_take_the_largest_active_increment():
    sim, links = build(('BD',), source='B')
    wire = ('link', links['BD'].id)
    sim.drains(
        [
            DrainEvent(Drain(wire, 'metric', metric), start, 60)
            for start, metric in [(0, 50), (10, 70)]
        ]
    )
    for when, metric in [(0, 51), (10, 71), (60, 71), (70, 1)]:
        sim.run_until(when)
        assert route_to(sim.network, 'B', '10.0.0.4').metric == metric
        assert route_to(sim.network, 'D', '10.0.0.2').metric == metric


def test_node_and_link_metric_drains_share_the_sending_interfaces_only():
    sim, links = build(('BD',), source='B')
    sim.drains(
        [
            DrainEvent(Drain(('device', 'B'), 'metric', 50), 0, 60),
            DrainEvent(Drain(('link', links['BD'].id), 'metric', 70), 0, 10),
        ]
    )
    for when, outgoing, incoming_route in [(0, 71, 121), (10, 51, 51), (60, 1, 1)]:
        sim.run_until(when)
        assert route_to(sim.network, 'B', '10.0.0.4').metric == outgoing
        assert route_to(sim.network, 'D', '10.0.0.2').metric == incoming_route


def test_two_plans_use_the_largest_node_metric_on_interfaces_and_loopback():
    sim, _ = build(('BD',), source='B')
    study = Study(sim.network, keep={'timeline': True})
    plans = [
        Plan(name, (Work('B', Drain(('device', 'B'), 'metric', metric), duration),))
        for name, metric, duration in [('long', 50, 60), ('short', 70, 10)]
    ]
    result = study.process(Schedule(()), 70, maintenance=plans)
    assert [
        (w['plan'], w['start'], w['end']) for w in result.sim['maintenance']['works']
    ] == [('long', 0, 60), ('short', 0, 10)]
    for device, destination in [('B', '10.0.0.4/32'), ('D', '10.0.0.2/32')]:
        assert [
            (row['time'], row['metric'])
            for row in result.sim['timeline']
            if row['event'] == 'RouteEvent'
            and row['action'] == 'update'
            and (row['device'], row['prefix']) == (device, destination)
        ] == [(0, 71), (10, 51), (60, 1)]


def test_last_resort_is_a_choice_by_each_router_not_a_source_path_program():
    net = Network()
    nodes = {name: net.add_device(name) for name in ('S', 'T', 'X', 'Y')}
    nodes['T'].add_loopback('lo', ipv4=['10.0.0.1/32'])
    wires = {
        pair: net.add_p2p(nodes[a], b, nodes[b], a, metric=metric, unnumbered=True)
        for pair, metric in [('SX', 1), ('XT', 1), ('ST', 5), ('XY', 10), ('YT', 10)]
        for a, b in [tuple(pair)]
    }
    net.add_source(oracle_igp)
    net.add_demand('s', 'S', '10.0.0.1', 1 * G)
    net.add_demand('x', 'X', '10.0.0.1', 2 * G)
    sim = Simulation(Environment(), net)
    sim.drains(
        DrainEvent(Drain(('link', wires[pair].id), 'last_resort'), 1, 1)
        for pair in ('SX', 'XT', 'ST')
    )
    sim.run_until(1)
    assert route_to(net, 'S', '10.0.0.1').metric == 2
    assert route_to(net, 'X', '10.0.0.1').metric == 20
    assert {
        pair: net.placement.carried[wires[pair].edge(pair[0])] / G for pair in wires
    } == pytest.approx({'SX': 1, 'XT': 0, 'ST': 0, 'XY': 3, 'YT': 3})
    sim.run_until(2)
    assert net.placement.carried[wires['XT'].edge('X')] / G == pytest.approx(3)


def test_releasing_a_mitigation_keeps_an_independent_hard_drain():
    sim, _ = build()
    target = ('device', 'B')
    sim.failures(
        Schedule(
            [FaultEvent((target,), 0, 2, 'drop')],
            mitigation_time={target: 0},
            drain={target: 'exclude'},
        )
    )
    sim.drains([DrainEvent(Drain(target), 1, 4)])
    sim.run_until(2)
    b = sim.network.device('B')
    assert b.node.config.excluded and not b.node.config.dropped
    sim.run_until(5)
    assert not b.node.config.excluded


def maintenance_fixture():
    sim, links = build(('AB', 'BD', 'AC', 'CD', 'AE', 'ED'), demand=8, fib=0)
    paths = {node: {links[f'A{node}'].id, links[f'{node}D'].id} for node in 'BCE'}
    requests = []

    def gate(req):
        requests.append(req)
        unavailable = {d.target[1] for d in (*req.drains, *req.candidate_effect)}
        unavailable.update(name for kind, name in req.down if kind == 'device')
        cut = {name for kind, name in req.down if kind == 'link'}
        live = sorted(
            node
            for node, wires in paths.items()
            if node not in unavailable and not (wires & cut)
        )
        if len(live) >= 2:
            return GateVerdict('held')
        return GateVerdict(
            'violated', violating_cases=tuple(live) or ('already-short',)
        )

    return Study(sim.network), links, gate, requests


def work(name, order=None, *, duration=60, site='west'):
    return Work(name, Drain(('device', name)), duration, order, (('site', site),))


def work_rows(result):
    return {row['work']: row for row in result.sim['maintenance']['works']}


def times(rows):
    return {name: (row['start'], row['end']) for name, row in rows.items()}


@pytest.mark.parametrize('window', [None, ((0, 150),)])
def test_plan_checks_candidate_against_earlier_admissions_at_same_instant(window):
    study, _, gate, requests = maintenance_fixture()
    plan = Plan(
        'upgrade',
        tuple(work(n, (i,)) for i, n in enumerate('BCE')),
        windows=window,
        gate='operating',
    )
    result = study.process(Schedule(()), 200, maintenance=[plan], gate=gate)
    rows = work_rows(result)
    assert times(rows) == {
        'B': (0, 60),
        'C': (60, 120),
        'E': (120, 180) if window is None else (None, None),
    }
    assert rows['B']['first_wait'] is None
    assert rows['C']['first_wait'] == dict(
        time=0,
        plan='upgrade',
        work='C',
        event='wait',
        reason='gate',
        details=[{'gate': 'operating', 'cases': ['E'], 'reason': None}],
    )
    assert rows['E']['first_wait']['reason'] == 'gate'
    assert rows['E']['first_wait']['time'] == 0
    assert requests[1].admitted == (('upgrade', 'B'),)
    assert requests[1].candidate == ('upgrade', 'C')
    assert requests[1].candidate_effect == (Drain(('device', 'C')),)
    assert result.sim['loss_integral'] == 0
    if window is not None:
        assert rows['E']['status'] == 'never_started'
        assert any(
            e['work'] == 'E' and e.get('reason') == 'windows' and e['time'] == 120
            for e in result.sim['maintenance']['events']
        )


def test_limits_do_not_let_waiting_work_hold_back_another_group():
    study, _, _, _ = maintenance_fixture()
    plan = Plan(
        'upgrade',
        (work('B', (1,)), work('C', (2,)), work('E', site='east')),
        limits=(Limit('site', 1),),
    )
    result = study.process(Schedule(()), 140, maintenance=[plan])
    rows = work_rows(result)
    assert times(rows) == {'B': (0, 60), 'C': (60, 120), 'E': (0, 60)}
    assert rows['B']['first_wait'] is rows['E']['first_wait'] is None
    assert rows['C']['first_wait'] == dict(
        time=0,
        event='wait',
        plan='upgrade',
        work='C',
        reason='limits',
        details={'group_by': 'site', 'value': 'west'},
    )
    assert result.sim['maintenance']['completed_at'] == 120


def test_site_limits_count_only_works_from_the_same_plan():
    study, _, _, _ = maintenance_fixture()
    plans = [
        Plan(name, (work(node),), limits=(Limit('site', 1),))
        for name, node in [('west', 'B'), ('east', 'C')]
    ]
    rows = work_rows(study.process(Schedule(()), 140, maintenance=plans))
    assert times(rows) == {'B': (0, 60), 'C': (0, 60)}
    assert all(row['first_wait'] is None for row in rows.values())


def test_a_window_opens_without_an_unrelated_network_event():
    study, _, _, _ = maintenance_fixture()
    plan = Plan('upgrade', (work('B', duration=2),), windows=((10, 12),))
    rows = work_rows(study.process(Schedule(()), 20, maintenance=[plan]))
    assert times(rows) == {'B': (10, 12)}
    assert rows['B']['first_wait'] == dict(
        time=0, event='wait', plan='upgrade', work='B', reason='windows', details=None
    )


def test_running_work_finishes_after_a_gate_break():
    study, links, gate, requests = maintenance_fixture()
    plan = Plan(
        'upgrade', tuple(work(n, (i,)) for i, n in enumerate('BCE')), gate='operating'
    )
    schedule = Schedule(
        (
            FaultEvent((('link', links['CD'].id),), 30, 60),
            FaultEvent((('link', links['AE'].id),), 40, 10),
        )
    )
    result = study.process(schedule, 200, maintenance=[plan], gate=gate)
    rows = work_rows(result)
    assert times(rows) == {'B': (0, 60), 'C': (60, 120), 'E': (120, 180)}
    assert [rows[n]['first_wait']['time'] for n in 'CE'] == [0, 0]
    assert [rows[n]['first_wait']['reason'] for n in 'CE'] == ['gate', 'gate']
    assert any(
        r.time == 30
        and r.candidate is None
        and r.down == (('link', links['CD'].id),)
        and r.admitted == (('upgrade', 'B'),)
        for r in requests
    )
    assert result.sim['loss_integral'] / G == pytest.approx(80)


def test_candidate_sees_outage_starting_at_the_instant_another_work_ends():
    study, links, gate, requests = maintenance_fixture()
    plan = Plan(
        'upgrade', tuple(work(n, (i,)) for i, n in enumerate('BCE')), gate='operating'
    )
    ae = ('link', links['AE'].id)
    schedule = Schedule([FaultEvent((ae,), 60, 10)])
    rows = work_rows(study.process(schedule, 200, maintenance=[plan], gate=gate))
    assert times(rows) == {'B': (0, 60), 'C': (120, 180), 'E': (60, 120)}
    check = next(
        r for r in requests if r.time == 60 and r.candidate == ('upgrade', 'C')
    )
    assert (check.down, check.admitted, check.drains) == ((ae,), (), ())


def test_running_records_gate_can_hold_back_an_ungated_candidate():
    study, _, gate, requests = maintenance_fixture()
    plans = [
        Plan('g', (work('B', (1,)),), gate='operating'),
        Plan('u', (work('C', (2,)),)),
    ]
    rows = work_rows(study.process(Schedule(()), 140, maintenance=plans, gate=gate))
    assert times(rows) == {'B': (0, 60), 'C': (60, 120)}
    wait = rows['C']['first_wait']
    assert (wait['time'], wait['reason'], wait['details'][0]['gate']) == (
        0,
        'gate',
        'operating',
    )
    assert any(r.candidate == ('u', 'C') and r.gate == 'operating' for r in requests)


def test_gate_receives_a_drop_and_its_later_mitigation_drain():
    study, links, gate, requests = maintenance_fixture()
    ae = ('link', links['AE'].id)
    plan = Plan('p', (work('B', (1,)), work('C', (2,))), gate='operating')
    schedule = Schedule(
        [FaultEvent((ae,), 5, effect='drop')],
        mitigation_time={ae: 10},
        drain={ae: 'exclude'},
    )
    study.process(schedule, 100, maintenance=[plan], gate=gate)
    at_drop = next(r for r in requests if r.time == 5 and r.candidate is None)
    at_mitigation = next(r for r in requests if r.time == 15 and r.candidate is None)
    assert (at_drop.down, at_drop.dropped, at_drop.drains) == (
        (),
        (ae,),
        (Drain(('device', 'B')),),
    )
    assert at_mitigation.dropped == (ae,)
    assert set(at_mitigation.drains) == {Drain(('device', 'B')), Drain(ae)}
    after_end = next(r for r in requests if r.time == 60 and r.candidate == ('p', 'C'))
    assert (after_end.admitted, after_end.drains) == ((), (Drain(ae),))


def test_maintenance_map_refuses_a_selection_other_than_each_work_alone():
    study, _, _, _ = maintenance_fixture()
    plan = Plan('p', (work('B'), work('C')))
    assert (
        len(
            study.process(Schedule(()), 90, maintenance={plan: {'any': 1}}).flow_results
        )
        == 2
    )
    with pytest.raises(ValueError, match=r'only \{any: 1\}.*p'):
        study.process(Schedule(()), 90, maintenance={plan: {'any': 2}})


def test_maintenance_reports_a_work_still_running_at_the_horizon():
    study, _, _, _ = maintenance_fixture()
    result = study.process(Schedule(()), 30, maintenance=[Plan('p', (work('B'),))])
    report = result.sim['maintenance']
    assert report['completed_at'] is None
    assert report['works'] == [
        dict(plan='p', work='B', status='running', start=0, end=None, first_wait=None)
    ]
    assert [row for row in report['events'] if row['time'] == 30] == [
        dict(time=30, plan='p', work='B', event='running')
    ]


def test_maintenance_admission_at_zero_uses_positive_zero():
    study, _, _, _ = maintenance_fixture()
    result = study.process(Schedule(()), 30, maintenance=[Plan('p', (work('B'),))])
    assert math.copysign(1, work_rows(result)['B']['start']) == 1


def test_gates_rank_works_across_plans_independently_of_record_order():
    study, _, gate, _ = maintenance_fixture()
    west = Plan('west', (work('B', (2,)),), gate='operating')
    east = Plan('east', (work('C', (1,)),), gate='operating')
    for plans in ([west, east], [east, west]):
        rows = work_rows(study.process(Schedule(()), 140, maintenance=plans, gate=gate))
        assert times(rows) == {'B': (60, 120), 'C': (0, 60)}
        assert rows['C']['first_wait'] is None
        assert rows['B']['first_wait']['time'] == 0
        assert rows['B']['first_wait']['reason'] == 'gate'
    for rank, message in [(None, 'missing'), ((2,), 'tied'), (('2',), 'incomparable')]:
        with pytest.raises(ValueError, match=rf'{message}.*C.*B'):
            study.process(
                Schedule(()),
                140,
                maintenance=[west, Plan('east', (work('C', rank),), gate='operating')],
                gate=gate,
            )


def test_unproved_gate_stops_with_its_reason_and_does_not_admit():
    study, _, _, _ = maintenance_fixture()
    plan = Plan(
        'upgrade', (work('B', duration=2),), windows=((10, 20),), gate='operating'
    )
    result = study.process(
        Schedule(()),
        20,
        maintenance=[plan],
        gate=lambda _: GateVerdict('refused', 'unproved', ('case-1',)),
    )
    assert result.sim['status'] == 'gate_refused'
    assert result.sim['end'] == 10
    assert result.sim['converged_at'] is None
    assert result.sim['gate_refusal'] == dict(
        gate='operating', reason='unproved', cases=['case-1']
    )
    assert times(work_rows(result)) == {'B': (None, None)}


def test_each_work_alone_has_its_own_run_and_ignores_plan_admission():
    sim, links = build()
    net = sim.network
    net.device('A').interface('ethC').configure(metric=2)
    net.device('B').configure(fib_update_time=0.05)
    works = tuple(
        Work(pair, Drain(('link', links[pair].id), 'metric', 99), 60)
        for pair in ('BD', 'CD')
    )
    study = Study(net, keep={'timeline': True})
    plan = Plan(
        'cost-out',
        works,
        windows=((100, 110),),
        limits=(Limit('unknown', 1),),
        gate='ignored',
    )
    isolated = study.process(Schedule(()), 120, maintenance={plan: {'any': 1}})
    assert [run['work'] for run in isolated.flow_results] == [
        dict(plan='cost-out', name=n) for n in ('BD', 'CD')
    ]
    assert [
        run['data']['sim']['loss_integral'] / G for run in isolated.flow_results
    ] == pytest.approx([1.5, 0])
    for run in isolated.flow_results:
        (row,) = run['data']['sim']['maintenance']['works']
        assert (row['start'], row['end'], row['first_wait']) == (0, 60, None)
    together = study.process(Schedule(()), 120, maintenance=[Plan('cost-out', works)])
    assert together.sim['loss_integral'] == 0
    assert times(work_rows(together)) == {'BD': (0, 60), 'CD': (0, 60)}
    assert any(
        e['event'] == 'FibEvent'
        and e['device'] == 'B'
        and e['prefix'] == '10.0.0.3/32'
        and tuple(e['nexthops']) == ('ethA',)
        and e['time'] == pytest.approx(0.05)
        for e in together.sim['timeline']
    )


def test_event_at_horizon_neither_sets_peak_nor_establishes_convergence():
    sim, links = build(fib=0.05)
    study = Study(sim.network, keep={'timeline': True})
    draw = FailureSet(excluded_links=(links['BD'].id,))
    row = study.iterations([draw], t0=0, horizon=0.05, restore=False).flow_results[0][
        'data'
    ]['sim']
    assert (row['start'], row['end'], row['horizon']) == (0, 0.05, 0.05)
    assert row['loss_integral'] / G == pytest.approx(0.25)
    assert row['max_utilization'] == pytest.approx(5 / 11)
    assert row['peak']['time'] == 0
    assert row['peak']['directions'] == [
        {'link': links['AB'].id, 'from': 'A'},
        {'link': links['AC'].id, 'from': 'A'},
        {'link': links['CD'].id, 'from': 'C'},
    ]
    assert (row['status'], row['converged_at'], row['last_fib_update']) == (
        'deadline_exceeded',
        None,
        None,
    )
    assert all(e['time'] < 0.05 for e in row['timeline'])


def test_budget_of_three_keeps_requested_horizon_separate_from_empty_coverage():
    sim, links = build(fib=0.05)
    draw = FailureSet(excluded_links=(links['BD'].id,))
    row = (
        Study(sim.network)
        .iterations([draw], horizon=0.1, event_budget=3, restore=False)
        .flow_results[0]['data']['sim']
    )
    assert (row['status'], row['engine_events']) == ('budget_exceeded', 3)
    assert (row['start'], row['end'], row['horizon']) == (1, 1, 0.1)
    assert row['peak'] is row['converged_at'] is None
    assert row['loss_integral'] == 0


def test_full_coverage_without_quiet_keeps_loss_and_last_fib_update():
    sim, links = build(fib=0.05)
    schedule = Schedule((FaultEvent((('link', links['BD'].id),), 0),))
    row = Study(sim.network).process(schedule, 0.1, quiet=0.06).sim
    assert row['status'] == 'deadline_exceeded'
    assert (row['start'], row['end'], row['horizon']) == (0, 0.1, 0.1)
    assert row['converged_at'] is None
    assert row['last_fib_update'] == pytest.approx(0.05)
    assert row['loss_integral'] / G == pytest.approx(0.25)
    assert row['peak']['time'] == pytest.approx(0.05)
    assert row['peak']['utilization'] == pytest.approx(10 / 11)


def test_half_open_window_counts_contention_but_not_excused_traffic():
    net = Network(q=G)
    a, b = net.add_device('A'), net.add_device('B')
    b.add_loopback('lo', ipv4=['10.0.0.2/32'])
    wire = net.add_p2p(a, 'out', b, 'in', unnumbered=True, speed=10 * G)
    net.add_source(oracle_igp)
    for name in ('x', 'y'):
        net.add_demand(name, 'A', '10.0.0.2', 8 * G)

    run = Study(net).process(Schedule([FaultEvent((('device', 'A'),), 1, 1)]), 2)

    # Both claims pass 5 of 8 for one second, then their failed source
    # excuses both. The recovery at the horizon is not observed.
    assert [row['delivered'] for row in run.baseline['flows']] == [5 * G, 5 * G]
    assert (run.sim['start'], run.sim['end'], run.sim['horizon']) == (0, 2, 2)
    assert run.sim['loss_integral'] == 6 * G
    assert run.sim['lost_by_reason'] == {'CONGESTION': 6 * G}
    assert run.sim['per_demand'] == {
        name: {'downtime': 1, 'unavailability': 0.5, 'loss_integral': 3 * G}
        for name in ('x', 'y')
    }
    assert run.sim['peak'] == {
        'utilization': 1,
        'time': 0,
        'directions': [{'link': wire.id, 'from': 'A'}],
    }
    assert [row['data']['excused'] for row in run.flow_results[0]['flows']] == [
        8 * G,
        8 * G,
    ]


def test_native_work_ending_exactly_at_horizon_is_complete():
    study, _, _, _ = maintenance_fixture()
    result = study.process(Schedule(()), 60, maintenance=[Plan('p', (work('B'),))])
    report = result.sim['maintenance']
    assert report['completed_at'] == 60
    assert report['works'] == [
        dict(plan='p', work='B', status='complete', start=0, end=60, first_wait=None),
    ]
    assert [(e['time'], e['event']) for e in report['events']] == [(0, 'start')]


@pytest.mark.parametrize('status', ['budget_exceeded', 'gate_refused'])
def test_native_maintenance_journal_excludes_early_stop_instant(status):
    study, _, _, _ = maintenance_fixture()
    plans = [
        Plan('B', (work('B', (1,), duration=10),)),
        Plan('C', (work('C', (2,), duration=11),)),
        Plan(
            'E', (work('E', (3,), duration=1),), windows=((10, 20),), gate='operating'
        ),
    ]
    if status == 'budget_exceeded':
        result = study.process(
            Schedule(()),
            30,
            maintenance=plans,
            gate=lambda _: GateVerdict('held'),
            event_budget=8,
        )
    else:
        result = study.process(
            Schedule(()),
            30,
            maintenance=plans,
            gate=lambda _: GateVerdict('refused', 'static slice unavailable'),
        )
    assert (result.sim['status'], result.sim['end'], result.sim['horizon']) == (
        status,
        10,
        30,
    )
    assert [
        (row['time'], row['event'], row['work'])
        for row in result.sim['maintenance']['events']
    ] == [
        (0, 'start', 'B'),
        (0, 'start', 'C'),
        (0, 'wait', 'E'),
    ]
    works = work_rows(result)
    assert works['E']['status'] == 'never_started' and works['E']['start'] is None
