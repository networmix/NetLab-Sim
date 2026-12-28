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

    def changed_at(self, at):
        return ()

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
    assert row.convergence == {'stable_from': 0}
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


def test_profile_reports_even_equal_steps_and_preserves_the_quiet_interval():
    doc = outage_line('drop', 1, 2, 9)
    del doc['questions']['q']['outages']
    doc['demands']['use']['scale'] = {
        'values': [2, 2, 3, 0.5, 1],
        'every': 2,
        'period': 10,
    }
    model = n.build_model(doc)
    request = n.ask(model, 'q')
    result = run(request, outputs=Outputs(delivery=True, tables_at=(0, 4, 9)))
    study = n.attach(model, request, result).studies[0]
    row = study.runs[0]
    assert [(e['instant'], e['kind'], e['element']['demand']) for e in row.events] == [
        (at, 'demand_change', 'use') for at in (2, 4, 6, 8)
    ]
    assert row.run['status'] == 'converged' and row.convergence == {'stable_from': 0}
    assert row.loss[0]['volume'] == 4
    assert [r['offered'] for r in row.delivery] == [8, 12, 2, 4]
    assert [
        study.records[c['table']]['offers']['rows'][0]['sources'][0]['units']
        for c in row.tables_at
    ] == [8, 12, 4]


def checked_run(model):
    solve = pytest.importorskip('ngraph.frontend').run

    def gate(call):
        for at, case in call.states:
            q = n.ask(
                model, 'safe/load', base=case, at=at, before=at == request.time.horizon
            )
            answer = n.attach(model, q, solve(q, workers=1))
            if answer.verdict == 'violated':
                return (
                    {**n.gate_violations(answer), 'question': 'safe/load', 'at': at},
                )
        return ()

    request = n.ask(model, 'q')
    return n.attach(model, request, run(request, gate=gate)).studies[0].runs[0]


def test_gate_uses_its_own_demand_clock_when_main_offers_are_constant():
    doc = outage_line('drop', 1, 2, 1)
    del doc['questions']['q']['outages']
    doc['demands']['check'] = {
        **doc['demands']['use'],
        'scale': {'values': [2, 1], 'every': 5, 'period': 10},
    }
    doc['maintenance'] = {
        'os': {
            'select': {'links': 'wire'},
            'duration': 2,
            'phases': [{'effect': 'down'}],
            'gate': ['safe'],
        }
    }
    doc['questions']['safe'] = {
        'questions': {'load': {'type': 'placement', 'demands': 'check', 'max_loss': 4}}
    }
    doc['questions']['q']['maintenance'] = ['os']
    model = n.build_model(doc)
    row = checked_run(model)
    assert [(e['instant'], e['kind']) for e in row.events] == [
        (0, 'task_wait'),
        (5, 'task_start'),
        (7, 'task_end'),
    ]


def test_control_reads_means_and_each_run_uses_its_own_redraws():
    from math import ceil

    doc = outage_line('drop', 1, 2, 4)
    del doc['questions']['q']['outages']
    doc['questions']['q'].update(seed=12, iterations=2)
    doc['demands']['use']['scale'] = {
        'distribution': 'lognormal',
        'mean': {'values': [1, 3], 'every': 5, 'period': 10},
        'sigma': 0.35,
        'redraw': {'every': 2, 'correlation': 0.4},
    }
    model = n.build_model(doc)
    request = n.ask(model, 'q')
    result = run(request, outputs=Outputs(delivery=True))
    control, *samples = n.attach(model, request, result).studies[0].runs
    assert [row['offered'] for row in control.delivery] == [4, 12]
    assert [e['instant'] for e in control.events] == [5]
    assert len(samples) == 2
    for i, sample in enumerate(samples, 1):
        timeline = request.demand_timeline(0, i)
        assert [e['instant'] for e in sample.events] == [2, 4, 5, 6, 8]
        for t in (0, 2, 4, 5, 6, 8):
            (row,) = [
                r for r in sample.delivery if r['interval'][0] <= t < r['interval'][1]
            ]
            assert row['offered'] == ceil(timeline.amounts(t)[0])


def test_repeated_profile_reuses_only_unchanged_forwarding(monkeypatch):
    doc = outage_line('drop', 4, 8, 4)
    doc['demands']['use']['scale'] = {'values': [1, 3], 'every': 1, 'period': 2}
    model = n.build_model(doc)
    request = n.ask(model, 'q')
    original = flows.derive_placement
    calls = []

    def place(state, *args, **kwargs):
        calls.append(tuple(d.rate for d in state.demands.values()))
        return original(state, *args, **kwargs)

    def prepare(calendar):
        monkeypatch.setattr(flows, 'derive_placement', place)

    inject(monkeypatch, prepare)
    result = run(request, outputs=Outputs(delivery=True, tables_at=(0, 3, 5, 9)))
    study = n.attach(model, request, result).studies[0]
    row = study.runs[0]
    assert [r['offered'] for r in row.delivery] == [4, 12] * 5
    assert [r['delivered'] for r in row.delivery] == [4, 10] * 2 + [0] * 4 + [4, 10]
    assert row.loss[0]['volume'] == 38
    assert [
        study.records[c['table']]['offers']['rows'][0]['sources'][0]['units']
        for c in row.tables_at
        if 'table' in c
    ] == [4, 12, 12]
    assert row.tables_at[2]['reason'] == 'capture_has_delivery_only_drop'
    # The initial 4 is already placed at baseline. Both the outage and
    # the repair invalidate reports even though the offers repeat.
    assert calls == [(12,), (4,), (12,), (4,), (12,)]


def test_notice_precedes_each_announced_element_without_changing_the_network():
    doc = outage_line('down', 2, 4, 1)
    links = doc['network']['links']
    links['backup'] = {**links['wire'], 'metric': 2}
    doc['failures']['cut'].update(links='**', any='all')
    outages = doc['questions']['q']['outages']
    outages[0]['notice'] = 0
    outages.append(dict(failures='cut', start=10, end=12, notice=9))
    model = n.build_model(doc)
    request = n.ask(model, 'q')
    row = n.attach(model, request, run(request)).studies[0].runs[0]
    assert [e['kind'] for e in row.events] == [
        'outage_notice',
        'outage_notice',
        'outage_start',
        'outage_start',
        'outage_end',
        'outage_end',
    ]
    for i, link in enumerate(('backup', 'wire')):
        start = row.events[i + 2]
        assert row.events[i] == {
            'instant': 2,
            'position': i + 1,
            'kind': 'outage_notice',
            'element': {'link': link},
            'cause': start['cause']['cause'],
            'start': 2,
            'end': 4,
        }
        assert start['position'] == i + 3


def test_notice_does_not_restart_quiet_time_or_promise_a_repair_at_the_horizon(
    monkeypatch,
):
    from dataclasses import replace

    # Deliver just the notice to isolate it from the eventual outage,
    # whose start always restarts the quiet interval.
    (cut,) = line(True).time.outages
    notice = replace(cut, start=8, end=10, known_from=6)
    inject(monkeypatch, lambda c: c.changes._at(Fraction(6)).notices.append(notice))
    row = run(line()).studies[0].runs[0]
    (event,) = row.events
    assert (event['instant'], event['kind'], event['start']) == (6, 'outage_notice', 8)
    assert 'end' not in event
    assert row.convergence == {'stable_from': 0}


def test_return_at_shutdown_retries_a_full_preparation_before_the_known_repair():
    doc = outage_line('down', 4, 9, 0, horizon=15)
    doc['questions']['q']['outages'][0]['notice'] = 0
    doc['network']['links']['spare'] = {
        **doc['network']['links']['wire'],
        'metric': 2,
    }
    doc['failures']['cut']['links'] = 'spare'
    doc['domains']['ip']['drain'] = {'soft': {'metric': 100}}
    doc['maintenance'] = {
        'os': {
            'select': {'links': 'wire'},
            'duration': 5,
            'phases': [{'drain': 'soft'}, {'after': 2, 'effect': 'down'}],
            'windows': [{'start': 3, 'end': 12}],
            'gate': ['safe'],
        }
    }
    doc['questions']['safe'] = {
        'questions': {'load': {'type': 'placement', 'demands': 'use', 'max_loss': 0}}
    }
    doc['questions']['q']['maintenance'] = ['os']
    row = checked_run(n.build_model(doc))
    assert [
        (e['instant'], e['kind']) for e in row.events if e['kind'].startswith('task_')
    ] == [
        (0, 'task_wait'),
        (3, 'task_start'),
        (5, 'task_return'),
        (7, 'task_start'),
        (9, 'task_phase'),
        (12, 'task_end'),
    ]


@pytest.mark.parametrize('effect', ['drop', 'down'])
def test_withdrawing_a_dropping_link_can_overload_its_neighbor(effect):
    doc = outage_line(effect, 1, 9, None)
    doc['network']['links']['other'] = dict(ends=['A', 'C'], capacity=10)
    doc['domains']['ip']['drain'] = {'soft': {'metric': 100}}
    doc['demands']['use']['rate'] = 12
    doc['maintenance'] = {
        'os': dict(
            select={'links': 'wire'},
            duration=2,
            phases=[{'drain': 'soft'}],
            windows=[dict(start=2, end=4)],
            gate=['safe'],
        )
    }
    doc['questions']['safe'] = dict(
        questions=dict(load=dict(type='placement', demands='use', max_utilization=0.9))
    )
    doc['questions']['q']['maintenance'] = ['os']
    row = checked_run(n.build_model(doc))
    # With a drop both paths still attract six. A withdrawal sends all
    # twelve to the neighbor. With a down link it already has that load.
    if effect == 'drop':
        assert row.tasks[0]['not_started'] == 1
        reason = next(e['reason'] for e in row.events if e['instant'] == 2)
        assert reason['checks'][0]['at'] == 2
        assert reason['checks'][0]['violations'][0]['value'] == 1
    else:
        assert row.tasks[0]['end'] == 4


@pytest.mark.parametrize('phases', [[], [{'effect': 'down'}]])
def test_peak_at_the_exact_return_cannot_veto_work(phases):
    doc = outage_line('down', 1, 2, None)
    doc['network']['links']['other'] = dict(ends=['A', 'C'], capacity=10)
    doc['demands']['use'].update(rate=8, scale=dict(values=[1, 3], every=6))
    doc['maintenance'] = {
        'os': dict(
            select={'links': 'wire'},
            duration=2,
            phases=phases,
            windows=[dict(start=4, end=6)],
            gate=['safe'],
        )
    }
    doc['questions']['safe'] = dict(
        questions=dict(load=dict(type='placement', demands='use', max_loss=0))
    )
    doc['questions']['q'].update(maintenance=['os'], outages=[])
    row = checked_run(n.build_model(doc))
    assert row.tasks[0]['end'] == 6
    assert row.loss[0]['volume'] == 16


@pytest.mark.parametrize(
    'early, late',
    [
        ([{'drain': 'soft'}], [{'drain': 'soft'}]),
        ([{'effect': 'down'}], [{'drain': 'soft'}]),
        ([{'effect': 'down'}], [{'effect': 'down'}]),
        ([{'effect': 'down'}], []),
    ],
)
def test_a_second_job_has_no_effect_until_the_first_one_ends(early, late):
    doc = outage_line('down', 1, 2, None)
    doc['domains']['ip']['drain'] = {'soft': {'metric': 100}}
    doc['maintenance'] = {
        'early': dict(select={'links': 'wire'}, duration=4, phases=early),
        'late': dict(
            select={'links': 'wire'},
            duration=5,
            phases=late,
            windows=[dict(start=2, end=7)],
            gate=['safe'],
        ),
    }
    doc['questions']['safe'] = dict(
        questions=dict(load=dict(type='placement', demands='use', max_loss=0))
    )
    doc['questions']['q'].update(maintenance=['early', 'late'], outages=[])
    model = n.build_model(doc)
    request = n.ask(model, 'q')
    calls = []
    result = run(request, gate=lambda call: calls.append(call) or ())
    row = n.attach(model, request, result).studies[0].runs[0]
    assert [t['end'] for t in row.tasks] == [4, 7]
    assert [(r.time, [t for t, _ in r.states]) for r in calls if r.candidate] == [
        (2, [4])
    ]
