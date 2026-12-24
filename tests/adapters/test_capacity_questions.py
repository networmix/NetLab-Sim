"""Campaign link rates at completion, in the gate and in the live network."""

import pytest

n = pytest.importorskip('netlab_model')

from netlab_sim.frontend import Outputs, run  # noqa: E402
from tests.adapters.test_campaign_questions import rollout, solve  # noqa: E402
from tests.adapters.test_model_frontend import outage_line  # noqa: E402
from tests.adapters.test_world_changes import checked_run  # noqa: E402


def change(rate, *, old=10, gate=False):
    doc = outage_line('down', 3, 7, 0, horizon=17)
    doc['network']['links']['wire']['capacity'] = old
    doc['demands']['use']['rate'] = 14
    doc['maintenance'] = {'tune': dict(duration=4, phases=[])}
    doc['campaigns'] = {
        'replace': dict(
            select={'links': 'wire'},
            set={'capacity': rate},
            start=0,
            via=['tune'],
            stages=[dict(first='100%', order=['name'])],
        )
    }
    doc['questions']['q'].update(campaigns=['replace'], outages=[])
    if gate:
        doc['maintenance']['tune']['gate'] = ['safe']
        doc['questions']['safe'] = dict(
            questions=dict(load=dict(type='placement', demands='use', max_loss=0))
        )
    return doc


def test_installation_changes_delivery_without_a_shutdown():
    row = solve(change(20))
    assert row.loss[0]['volume'] == 4 * 4
    (end,) = [e for e in row.events if e['kind'] == 'task_end']
    assert end['instant'] == 4 and end['set'] == {'capacity': {'value': 20}}


def test_circuit_loss_at_installation_and_repair_use_the_new_nominal():
    doc = change(20)
    doc['units']['resolution'] = 0.5
    doc['physical'] = {
        'west': {},
        'east': {},
        'red': {'ends': ['west', 'east']},
        'blue': {'ends': ['west', 'east']},
    }
    for node, site in [('A', 'west'), ('C', 'east')]:
        doc['network']['nodes'][node]['location'] = site
    doc['network']['links']['wire']['via'] = {'red': 1, 'blue': 1}
    doc['failures']['cut'] = {'physical': 'red'}
    doc['questions']['q']['outages'] = [dict(failures='cut', start=4, end=7)]
    row = solve(doc)
    assert row.loss[0]['volume'] == 4 * 7
    assert next(e['set'] for e in row.events if e['kind'] == 'task_end') == {
        'capacity': {'value': 20}
    }


@pytest.mark.parametrize('rate', [0.5, 2**54])
def test_preflight_checks_even_values_that_would_install_after_the_horizon(rate):
    doc = change(rate)
    doc['campaigns']['replace']['start'] = 18
    request = n.ask(n.build_model(doc), 'q')
    with pytest.raises(n.Refused) as exc:
        run(request)
    (issue,) = exc.value.refusals
    assert issue.rule == 'range'
    assert issue.places[0].key_path == ('network', 'links', 'wire', 'capacity')


def test_reduction_waits_for_a_peak_after_completion_and_starts_before_it_ends():
    doc = change(10, old=20, gate=True)
    doc['demands']['use'].update(rate=4, scale={'values': [2, 3, 2], 'every': 6})
    row = checked_run(n.build_model(doc))
    assert row.loss[0]['volume'] == 0
    assert [
        (e['instant'], e['kind']) for e in row.events if e['kind'].startswith('task_')
    ] == [
        (0, 'task_wait'),
        (8, 'task_start'),
        (12, 'task_end'),
    ]
    assert (
        next(e['reason'] for e in row.events if e['kind'] == 'task_wait')['checks'][0][
            'at'
        ]
        == 6
    )


@pytest.mark.parametrize(
    'old,rate,expected', [(20, 10, [0, 4, 8, 11, 17]), (10, 20, [0, 4])]
)
def test_only_a_reduction_extends_the_gate_through_later_announced_changes(
    old, rate, expected
):
    doc = change(rate, old=old, gate=True)
    doc['questions']['q']['outages'] = [dict(failures='cut', start=8, end=11, notice=8)]
    doc['network']['links']['other'] = dict(ends=['A', 'C'], capacity=20)
    doc['failures']['cut']['links'] = 'other'
    calls = []
    solve(doc, lambda call: calls.append(call) or ())
    first = calls[0]
    assert [t for t, case in first.states] == expected
    assert not first.states[0][1].capacities
    assert [v for _, v in first.states[1][1].capacities] == [rate]


def test_a_capture_cannot_replay_a_replacement_with_the_file_rate():
    model = n.build_model(change(20))
    request = n.ask(model, 'q')
    result = run(request, outputs=Outputs(tables_at=(0, 4), loads=True))
    row = n.attach(model, request, result).studies[0].runs[0]
    before, after = row.tables_at
    assert 'table' in before
    assert after == {'instant': 4, 'reason': 'unsupported_capture_action'}
    sent, reverse = row.loads[0].directions
    assert [(i.start, i.value, i.capacity) for i in sent] == [(0, 10, 10), (4, 14, 20)]
    assert [(i.start, i.value, i.capacity) for i in reverse] == [(0, 0, 10), (4, 0, 20)]


def test_matching_the_installed_rate_triggers_rollback_to_the_original_nominal():
    doc = rollout(2)
    doc['campaigns']['pilot']['set'] = {'capacity': 20}
    doc['failures']['cut']['match'] = {'capacity': 20}
    model = n.build_model(doc)
    request = n.ask(model, 'q')
    result = run(request, outputs=Outputs(loads=True))
    row = n.attach(model, request, result).studies[0].runs[0]
    assert row.campaigns[0]['outcome'] == 'closed'
    assert [
        (e['instant'], e['set']['capacity'])
        for e in row.events
        if e['kind'] == 'task_end' and e['element']['task'][2] == 'ab/l2'
    ] == [
        (2, {'value': 20}),
        (6, {'value': 10}),
    ]
    assert any(
        [(i.start, i.capacity) for i in d] == [(0, 10), (2, 20), (6, 10)]
        for d in row.loads[0].directions
    )


def test_an_equal_nominal_needs_no_installation():
    row = solve(change(10))
    assert not any(e['kind'].startswith('task_') for e in row.events)
    assert row.loss[0]['volume'] == 4 * 17


def test_another_job_does_not_extend_an_increases_gate_past_installation():
    doc = change(20, gate=True)
    doc['network']['links']['other'] = dict(ends=['A', 'C'], capacity=10)
    doc['demands']['use'].update(rate=4, scale={'values': [1, 2, 1], 'every': 6})
    doc['maintenance']['inspect'] = dict(
        select={'links': 'other'},
        duration=8,
        phases=[dict(effect='down')],
        windows=[dict(start=1, end=9)],
    )
    doc['questions']['q']['maintenance'] = ['inspect']
    calls = []
    solve(doc, lambda call: calls.append(call) or ())
    assert [
        [t for t, _ in call.states]
        for call in calls
        if call.candidate and call.candidate.identity[0] == 'inspect'
    ] == [[1, 4]]
