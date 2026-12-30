"""Campaigns from a written model through the time frontend."""

import pytest

n = pytest.importorskip('netlab_model')
from netlab_sim.frontend import run  # noqa: E402
from tests.adapters.test_health_questions import network  # noqa: E402


def rollout(parallel=1):
    doc = network()
    links = ['ab/l1', 'ab/l2']
    doc['network']['links']['ab']['links'] = {
        f'l{i}': dict(ends=['a', 'b'], capacity=10, attrs={'version': 40})
        for i in [1, 2]
    }
    doc['maintenance'] = {
        p: dict(duration=2, phases=[], max_parallel=parallel) for p in ['apply', 'undo']
    }
    doc['campaigns'] = {
        'pilot': dict(
            select={'links': links},
            set={'attrs.version': 41},
            start=0,
            stages=[dict(hold=1, first='100%', order=['name'])],
            via=['apply'],
            healthy=['lag'],
            rollback=dict(after=2, via=['undo']),
        )
    }
    doc['failures'] = {'cut': dict(links=links[0], match={'attrs.version': 41})}
    doc['questions']['q'].update(
        campaigns=['pilot'], outages=[{'failures': 'cut', 'while': 'matches'}]
    )
    return doc


def solve(doc, gate=None):
    model = n.build_model(doc)
    request = n.ask(model, 'q')
    result = run(request, gate=gate)
    return n.attach(model, request, result).studies[0].runs[0]


def test_campaign_withdraws_only_the_waiter_after_suspension():
    row = solve(rollout())
    # One link runs 41 from completion at 2 through rollback at 6.
    (versions,) = row.values
    assert (versions['most'], versions['most_time']) == (2, 4)
    assert row.campaigns[0]['outcome'] == 'closed'
    assert [
        (e['instant'], e['kind'], e['element'], e['cause'])
        for e in row.events
        if e['kind'] in ('failed', 'repaired')
    ] == [
        (2, 'failed', {'link': 'ab/l1'}, {'kind': 'value', 'failure': 'cut'}),
        (6, 'repaired', {'link': 'ab/l1'}, {'kind': 'value', 'failure': 'cut'}),
    ]
    assert [
        (e['instant'], e['kind'], e.get('reason', {}).get('kind'))
        for e in row.events
        if e['kind'] in ('task_wait', 'task_withdrawn')
    ] == [
        (0, 'task_wait', 'parallel'),
        (2, 'task_wait', 'campaign'),
        (4, 'task_withdrawn', None),
    ]
    assert [e['kind'] for e in row.events if e['instant'] == 4] == [
        'campaign_closed',
        'task_withdrawn',
        'task_start',
    ]
    affected, sick = [
        e for e in row.events if e['instant'] == 2 and e['kind'].startswith('campaign_')
    ]
    assert affected['targets'] == sick['targets'] == (('links', 'ab/l1'),)
    assert affected['affected'] == sick['ill'] == 1 and sick['of'] == 2
    assert [r['done'] for r in row.tasks] == [1, 1]
    assert all(r['not_started'] == r['not_finished'] == 0 for r in row.tasks)
    assert [
        (e['instant'], e['set']['attrs.version'])
        for e in row.events
        if e['kind'] == 'task_end'
    ] == [(2, {'value': 41}), (6, {'value': 40})]


def test_a_failed_target_skips_its_gate_even_when_the_replacement_repairs_it():
    doc = rollout(2)
    doc['questions']['ok'] = dict(
        questions=dict(up=dict(type='placement', demands='d', max_loss=0))
    )
    doc['maintenance']['undo'].update(gate=['ok'], require={'min_up': '100%'})
    checks = []
    row = solve(doc, lambda call: checks.append(call) or ())
    assert [r['done'] for r in row.tasks] == [2, 2]
    (check,) = checks
    assert check.candidate.target == 1
    assert [(t, len(case.causes)) for t, case in check.states] == [(4, 1)]


def test_another_task_sees_the_repair_in_its_forecast():
    doc = rollout(2)
    doc['maintenance']['inspect'] = dict(
        select={'links': 'spare'},
        duration=3,
        phases=[],
        windows=[dict(start=5, end=8)],
        gate=['ok'],
    )
    doc['questions']['ok'] = dict(
        questions=dict(up=dict(type='placement', demands='d', max_loss=0))
    )
    doc['questions']['q']['maintenance'] = ['inspect']
    checks = []
    solve(doc, lambda call: checks.append(call) or ())
    (check,) = [
        c for c in checks if c.candidate and c.candidate.identity[0] == 'inspect'
    ]
    assert [(t, len(case.causes)) for t, case in check.states] == [(5, 1), (6, 0)]


def test_a_new_stage_waits_for_the_pilot_and_holds_again():
    doc = rollout()
    doc['questions']['q']['outages'] = []
    doc['campaigns']['pilot']['stages'] = [
        dict(first=1, order=['name'], hold=1),
        dict(first='100%', order=['name'], hold=2),
    ]
    row = solve(doc)
    assert [
        (e['instant'], e['kind'], e['stage']) for e in row.events if 'stage' in e
    ] == [
        (0, 'campaign_stage', 0),
        (3, 'campaign_stage', 1),
        (7, 'campaign_finished', 1),
    ]


def test_new_fault_interrupts_only_running_work_on_the_failed_target():
    doc = rollout(2)
    doc['questions']['q']['outages'] = [dict(failures='cut', start=1, end=2)]
    doc['failures']['cut'] = {'links': 'ab/l1'}
    row = solve(doc)
    assert [
        (e['instant'], e['kind'], e['element']['task'][-1])
        for e in row.events
        if e['kind'] in ('task_interrupt', 'task_end')
    ] == [
        (1, 'task_interrupt', 'ab/l1'),
        (2, 'task_end', 'ab/l2'),
        (3, 'task_end', 'ab/l1'),
    ]
    assert row.tasks[0]['done'] == 2


def test_a_running_job_keeps_its_patch_when_superseded():
    doc = rollout()
    doc['campaigns']['next'] = {
        **doc['campaigns']['pilot'],
        'start': 1,
        'set': {'attrs.version': 42},
    }
    doc['questions']['q']['campaigns'] = ['pilot', 'next']
    row = solve(doc)
    assert [
        (e['instant'], e['set']['attrs.version']['value'])
        for e in row.events
        if e['kind'] == 'task_end'
    ] == [(2, 41), (4, 42), (6, 42)]
    assert row.tasks[0]['done'] == 3


def test_unordered_selection_disputes_a_single_place():
    doc = rollout()
    doc['campaigns']['pilot']['stages'] = [dict(select={'links': ['ab/l1', 'ab/l2']})]
    assert solve(doc).run['status'] == 'disputed'


def test_fraction_and_absence_use_the_bound_forms():
    doc = rollout()
    doc['campaigns']['pilot']['set']['attrs.version'] = 4.1
    doc['failures']['cut']['match'] = {'attrs.version': 4.1}
    del doc['network']['links']['ab']['links']['l1']['attrs']
    row = solve(doc)
    assert [
        e['set']['attrs.version'] for e in row.events if e['kind'] == 'task_end'
    ] == [{'number': '41/10'}, {'absent': True}]


def test_an_ordinary_plan_also_limits_parallel_work_and_checks_its_requirement():
    doc = rollout()
    del doc['campaigns'], doc['questions']['q']['campaigns'], doc['maintenance']['undo']
    for i, link in enumerate(doc['network']['links']['ab']['links'].values()):
        link['attrs']['turn'] = i
    doc['maintenance']['apply'].update(
        select={'links': ['ab/l1', 'ab/l2']}, order=['attrs.turn']
    )
    doc['questions']['q'].update(maintenance=['apply'], outages=[])
    doc['failures']['cut'] = {'links': 'ab/l1'}
    assert [e['instant'] for e in solve(doc).events if e['kind'] == 'task_start'] == [
        0,
        2,
    ]
    doc['questions']['q']['outages'] = [dict(failures='cut', start=0, end=3)]
    doc['maintenance']['apply'].update(require={'min_up': '100%'})
    row = solve(doc)
    assert [
        (e['instant'], e['element']['task'][-1])
        for e in row.events
        if e['kind'] == 'task_start'
    ] == [(0, 'ab/l2'), (3, 'ab/l1')]
    assert (
        next(e for e in row.events if e['kind'] == 'task_wait')['reason']['kind']
        == 'require'
    )


@pytest.mark.parametrize('notice', [None, 5])
def test_unrelated_changes_do_not_recheck_the_gate_of_a_failed_target(notice):
    doc = rollout()
    doc['questions']['ok'] = dict(
        questions=dict(up=dict(type='placement', demands='d', max_loss=0))
    )
    doc['maintenance']['undo'].update(gate=['ok'], duration=4)
    doc['failures']['other'] = {'links': 'spare'}
    other = dict(failures='other', start=5, end=7)
    if notice is not None:
        other['notice'] = notice
    doc['questions']['q']['outages'].append(other)
    checks = []
    row = solve(doc, lambda call: checks.append(call) or ())
    assert not checks
    assert row.tasks[1]['end'] == 8


def test_equal_starts_do_not_use_the_campaign_name_to_fill_a_single_place():
    doc = rollout()
    doc['questions']['q']['outages'] = []
    first = doc['campaigns']['pilot']
    first['select'] = {'links': 'ab/l1'}
    doc['campaigns']['second'] = {**first, 'select': {'links': 'ab/l2'}}
    doc['questions']['q']['campaigns'] = ['second', 'pilot']
    assert solve(doc).run['status'] == 'disputed'


def test_sick_targets_change_without_restarting_rollback_or_splitting_the_interval():
    doc = rollout(2)
    doc['failures'] = {'left': {'links': 'ab/l1'}, 'right': {'links': 'ab/l2'}}
    doc['questions']['q']['outages'] = [
        {'failures': 'left', 'start': 3, 'end': 4},
        {'failures': 'right', 'start': 4, 'end': 8},
    ]
    doc['health']['lag'].update(links=['ab/l1', 'ab/l2'], require={'min_up': '100%'})
    row = solve(doc)
    for kind in ('campaign_affected', 'campaign_sick'):
        assert [
            (e['instant'], e['targets']) for e in row.events if e['kind'] == kind
        ] == [(3, (('links', 'ab/l1'),)), (4, (('links', 'ab/l2'),))]
    assert list(map(tuple, row.campaigns[0]['sick'])) == [(3, 5, 1, 2)]
    assert row.campaigns[0]['end'] == 5


def test_shutdown_order_survives_a_sick_campaign():
    doc = rollout(3)
    cables = doc['network']['links']['ab']['links']
    cables['l3'] = dict(ends=['a', 'b'], capacity=10, attrs={'version': 40})
    targets = ['ab/l1', 'ab/l2', 'ab/l3']
    doc['health']['lag'].update(
        links=targets, require={'min_up': '100%'}, counts=['failures']
    )
    pilot = doc['campaigns']['pilot']
    pilot['select']['links'] = targets
    pilot['stages'] = [
        dict(first=1, order=['name'], hold=1),
        dict(first='100%', order=['name']),
    ]
    del pilot['rollback'], doc['maintenance']['undo']
    doc['maintenance']['apply'].update(
        duration=4,
        phases=[{'drain': 'soft'}, {'after': 1, 'effect': 'down'}],
        gate=['safe'],
    )
    doc['questions']['safe'] = dict(
        questions=dict(load=dict(type='placement', demands='d', max_loss=0))
    )
    doc['questions']['q'].update(
        horizon=20, outages=[dict(failures='cut', start=6, end=8)]
    )

    def gate(call):
        for at, case in call.states:
            if len(case.failures.links) == 3:
                return (
                    dict(
                        question='safe/load',
                        at=at,
                        violations=[
                            dict(
                                state=(),
                                study=None,
                                case=0,
                                bound='max_loss',
                                value=15,
                                limit=0,
                            )
                        ],
                    ),
                )
        return ()

    row = solve(doc, gate)
    assert row.run['status'] == 'converged'
    assert [
        (e['kind'], e['element']['task'][-1])
        for e in row.events
        if e['instant'] == 6 and 'task' in e['element']
    ] == [('task_phase', 'ab/l2'), ('task_return', 'ab/l3'), ('task_wait', 'ab/l3')]
    wait = next(e for e in row.events if e['instant'] == 6 and e['kind'] == 'task_wait')
    assert wait['reason'] == {'kind': 'campaign', 'campaign': 'pilot'}
