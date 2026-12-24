"""Inject known schedules at the Model adapter boundary."""

from fractions import Fraction

import pytest

n = pytest.importorskip('netlab_model')

from netlab_sim._adapter import ModelNetwork  # noqa: E402
from netlab_sim._model import flows, igp  # noqa: E402
from netlab_sim.frontend import Outputs, run  # noqa: E402
from tests.adapters.test_model_frontend import outage_line  # noqa: E402


class Timeline:
    def __init__(self, calendar, steps):
        self.calendar = calendar
        self.steps = steps
        self.visits = []
        calendar.changes.offers(self)

    def next_change(self, after):
        self.visits.append(self.calendar.sim.env.now)
        return next((t for t in self.steps if t > after), None)

    def amounts(self, at):
        return self.steps[at]


def inject(monkeypatch, setup):
    schedule = ModelNetwork.schedule

    def prepare(model, sim, *args):
        calendar = schedule(model, sim, *args)
        setup(calendar)
        return calendar

    monkeypatch.setattr(ModelNetwork, 'schedule', prepare)


def line(outage=False):
    doc = outage_line('drop', 1, 2, 4)
    if not outage:
        del doc['questions']['q']['outages']
    return n.ask(n.build_model(doc), 'q')


def test_only_demand_changes_preserve_routes_and_quiet_time(monkeypatch):
    timelines = []
    placements = []
    original = flows.derive_placement

    def place(state, *args, **kwargs):
        placements.append(tuple(d.rate for d in state.demands.values()))
        return original(state, *args, **kwargs)

    def prepare(calendar):
        def no_routes(*args, **kw):
            pytest.fail('demand alone triggered a shortest path calculation')

        monkeypatch.setattr(igp, '_routes', no_routes)
        monkeypatch.setattr(flows, 'derive_placement', place)
        timelines.append(Timeline(calendar, {2: (8,), 4: (12,), 6: (2,), 8: (13,)}))

    inject(monkeypatch, prepare)
    outputs = Outputs(delivery=True, tables_at=(0, 4, 9))
    (study,) = run(line(), outputs=outputs).studies
    (row,) = study.runs
    assert timelines[0].visits == [0, 2, 4, 6, 8]
    assert placements == [(8,), (12,), (2,), (13,)]
    assert [r['offered'] for r in row.delivery] == [4, 8, 12, 2, 13]
    assert [r['delivered'] for r in row.delivery] == [4, 8, 10, 2, 10]
    assert row.loss[0]['volume'] == 10
    assert row.run['status'] == 'converged'
    assert row.convergence == {'start': 0}
    assert [
        study.records[c['table']]['offers']['rows'][0]['sources'][0]['units']
        for c in row.tables_at
    ] == [4, 12, 13]


def test_same_units_skip_placement_and_advance_to_the_next_step(monkeypatch):
    request = line()
    timelines = []

    def prepare(calendar):
        def unexpected(*args, **kwargs):
            pytest.fail('unchanged offers should not trigger placement')

        monkeypatch.setattr(flows, 'derive_placement', unexpected)
        timelines.append(Timeline(calendar, {1: (4,), 3: (Fraction(7, 2),), 10: (5,)}))

    inject(monkeypatch, prepare)
    row = run(request).studies[0].runs[0]
    assert timelines[0].visits == [0, 1, 3]
    assert row.run['status'] == 'converged'
    assert row.loss[0]['volume'] == 0


def test_a_fault_born_during_the_run_and_offers_at_both_ends(monkeypatch):
    request = line(True)
    fault = request.time.outages[0]

    def prepare(calendar):
        from dataclasses import replace

        calendar.sim.at(5, lambda: calendar.add_fault(replace(fault, start=5, end=8)))
        Timeline(calendar, {5: (7,), 8: (9,)})

    inject(monkeypatch, prepare)
    row = run(request, outputs=Outputs(delivery=True)).studies[0].runs[0]
    assert [(e['instant'], e['kind']) for e in row.events] == [
        (1, 'outage_start'),
        (2, 'outage_end'),
        (5, 'failed'),
        (8, 'repaired'),
    ]
    assert [(r['interval'], r['offered'], r['delivered']) for r in row.delivery] == [
        ((0, 1), 4, 4),
        ((1, 2), 4, 0),
        ((2, 5), 4, 4),
        ((5, 8), 7, 0),
        ((8, 10), 9, 9),
    ]
    assert row.loss[0]['volume'] == 25
    assert row.run['status'] == 'deadline_exceeded'


def test_measured_controller_reads_new_joint_offer_only_when_due(monkeypatch):
    from tests.adapters.test_tunnel_questions import PATHS, Controller, document

    model = n.build_model(document())
    request = n.ask(model, 'loss')
    controller = Controller(model, PATHS, None, ())
    inject(
        monkeypatch,
        lambda calendar: Timeline(calendar, {15000: (16, 16, 16), 30000: (24, 24, 24)}),
    )
    run(request, controller=controller)
    healthy, read = controller.asked
    assert healthy.time < 0
    assert read.time == 30000
    assert controller.offers(read) == {('gold', 'R', 'E1'): 24, ('bulk', 'R', 'E1'): 24}


def test_only_actual_demand_changes_do_not_wake_health(monkeypatch):
    from tests.adapters.test_health_questions import network

    doc = network()
    del doc['questions']['q']['outages']
    request = n.ask(n.build_model(doc), 'q')
    calls = []

    def prepare(calendar):
        advance = calendar.operations.advance

        def observe(now, active):
            calls.append(now)
            return advance(now, active)

        monkeypatch.setattr(calendar.operations, 'advance', observe)
        Timeline(calendar, {3: (10,), 7: (20,)})

    inject(monkeypatch, prepare)
    run(request)
    assert calls == [0]


def test_a_completion_can_replace_its_shutdown_with_an_immediate_fault(monkeypatch):
    from dataclasses import replace

    from tests.adapters.test_health_questions import network

    doc = network()
    doc['maintenance'] = {
        'os': {
            'select': {'links': 'ab/line[1]'},
            'duration': 3,
            'phases': [{'effect': 'down'}],
        }
    }
    doc['questions']['q'].update(
        maintenance=['os'], outages=[dict(failures='cut', start=9, end=10)]
    )
    request = n.ask(n.build_model(doc), 'q')
    fault = request.time.outages[0]
    applied = []
    apply = ModelNetwork.apply

    def prepare(calendar):
        finish = calendar.operations.finish

        def on_finish(now):
            existed = bool(calendar.operations.running)
            finish(now)
            if existed and not calendar.operations.running:
                calendar.add_fault(replace(fault, start=now, end=7))

        def record(*args, **kwargs):
            applied.append(calendar.sim.env.now)
            return apply(*args, **kwargs)

        monkeypatch.setattr(ModelNetwork, 'apply', record)
        monkeypatch.setattr(calendar.operations, 'finish', on_finish)
        Timeline(calendar, {3: (17,)})

    inject(monkeypatch, prepare)
    row = run(request).studies[0].runs[0]
    assert [e['kind'] for e in row.events if e['instant'] == 3] == [
        'task_end',
        'failed',
    ]
    assert row.health[0]['broken'] == ((0, 7), (9, 10))
    assert 3 not in applied


def test_two_touching_faults_and_new_offers_keep_tunnels_down(monkeypatch):
    from tests.adapters.test_tunnel_questions import PATHS, Controller, document, events

    doc = document(
        {'links': 'P1-E1', 'effect': 'down'},
        outages=[
            {'failures': 'cut', 'start': 0, 'end': 5000},
            {'failures': 'cut', 'start': 5000, 'end': 10000},
        ],
    )
    model = n.build_model(doc)
    controller = Controller(model, PATHS, None, ())
    inject(monkeypatch, lambda calendar: Timeline(calendar, {5000: (15, 15, 15)}))
    row = run(n.ask(model, 'loss'), controller=controller).studies[0].runs[0]
    assert [e['instant'] for e in events(row, 'tunnel_down')] == [0, 0]


def test_campaign_withdrawal_is_an_observation_after_the_takeover(monkeypatch):
    from types import SimpleNamespace as Row

    from netlab_sim._campaigns import Campaigns
    from tests.adapters.test_health_questions import network
    from tests.test_campaigns import release

    doc = network()
    doc['maintenance'] = {
        'apply': {
            'select': {'links': 'ab/line[1]'},
            'duration': 2,
            'phases': [{'drain': 'soft'}],
            'windows': [{'start': 7, 'end': 10}],
        }
    }
    doc['questions']['q'].update(maintenance=['apply'], outages=[])
    request = n.ask(n.build_model(doc), 'q')

    def prepare(calendar):
        releases = (
            release('pilot', 0, ((0, 1),), n=1),
            release('new', 1, ((0, 0),), n=1),
        )
        ops = calendar.operations
        ops.campaigns = Campaigns(releases, (Row(initial=(0,)),), (((0,),), ((0,),)))
        ops.values = ops.campaigns.initial.copy()
        ops.pairs[next(iter(ops.tasks))] = (0, 0)

    inject(monkeypatch, prepare)
    row = run(request).studies[0].runs[0]
    assert [e['kind'] for e in row.events if e['instant'] == 1] == [
        'campaign_stage',
        'campaign_displaced',
        'campaign_finished',
        'task_withdrawn',
    ]
    wait = next(e for e in row.events if e['kind'] == 'task_wait')
    assert row.events[-1] == dict(
        instant=1,
        position=4,
        kind='task_withdrawn',
        element=wait['element'],
        cause='apply',
    )
    assert row.tasks == (
        dict(plan='apply', done=0, not_started=0, not_finished=0, end=0),
    )
