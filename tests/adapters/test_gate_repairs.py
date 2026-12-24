"""A gate checks what the work does beyond repairing its own target."""

import pytest

n = pytest.importorskip('netlab_model')

from tests.adapters.test_campaign_questions import solve  # noqa: E402
from tests.adapters.test_capacity_questions import change  # noqa: E402
from tests.adapters.test_world_changes import checked_run  # noqa: E402


def paths(count, rate, horizon):
    nodes = {
        x: dict(detection_time=0, fib_update_time=0)
        for x in ['A', 'B', *(f'R{i}' for i in range(1, count + 1))]
    }
    links = {}
    for i in range(1, count + 1):
        links[f'a{i}'] = dict(ends=['A', f'R{i}'], capacity=12)
        links[f'b{i}'] = dict(ends=[f'R{i}', 'B'], capacity=12)
    return dict(
        units=dict(resolution=1),
        network=dict(nodes=nodes, links=links),
        domains=dict(
            net=dict(
                nodes='**',
                spf_delay=0,
                drain=dict(hard='exclude', soft=dict(metric=100)),
                forwarding=dict(routing='shortest_paths', admission='none'),
            )
        ),
        demands=dict(d=dict(source='A', destination='B', rate=rate)),
        questions=dict(
            q=dict(type='loss_over_time', demands='d', horizon=horizon),
            safe=dict(
                questions=dict(load=dict(type='placement', demands='d', max_loss=0))
            ),
        ),
    )


def repair(target, field, new):
    return dict(
        select=target,
        set={field: new},
        start=2,
        via=['fix'],
        stages=[dict(first='100%', order=['name'])],
    )


@pytest.mark.parametrize('drained, cut', [(False, False), (True, False), (True, True)])
def test_a_live_repair_of_a_dropping_router_can_return_it_before_a_peak(drained, cut):
    doc = paths(2, 12 if drained else 24, 20 if drained else 30)
    doc['network']['nodes']['R1']['attrs'] = dict(version=40)
    doc['failures'] = dict(
        bug=dict(nodes='R1', effect='drop', match={'attrs.version': 40})
    )
    doc['campaigns'] = dict(patch=repair(dict(nodes='R1'), 'attrs.version', 41))
    doc['maintenance'] = dict(
        fix=dict(duration=2 if drained else 3, phases=[], gate=['safe'])
    )
    q = doc['questions']['q']
    q.update(
        campaigns=['patch'],
        outages=[{'failures': 'bug', 'start': 0, 'while': 'matches'}],
    )
    if drained:
        doc['demands']['d']['scale'] = dict(values=[1, 1, 3, 3], every=5)
        doc['health'] = dict(
            protect=dict(
                nodes='R1',
                require=dict(min_passing='100%'),
                counts=['failures'],
                hold=3,
                phases=[dict(drain='hard')],
            )
        )
    if cut:
        doc['failures']['cut'] = dict(nodes='R1')
        q['outages'].append(dict(failures='cut', start=3, end=6, notice=5))
    # No question, even when a temporary cut hides the repair until 6.
    row = solve(doc, lambda call: pytest.fail(f'unexpected gate at {call.time}'))
    assert row.tasks[0]['end'] == (4 if drained else 5)
    # Either half of 24 drops for five seconds or the peak exceeds 24 by 12.
    assert sum(loss['volume'] for loss in row.loss) == (10 if drained else 5) * 12


@pytest.mark.parametrize('neighbor', [False, True])
def test_an_earlier_drain_matters_only_if_it_also_takes_a_working_link(neighbor):
    doc = paths(3, 12, 12)
    doc['demands']['d']['scale'] = dict(values=[1, 1, 3], every=2, period=6)
    doc['failures'] = dict(cut=dict(links='a2'))
    doc['maintenance'] = dict(
        os=dict(
            select=dict(nodes='R2'),
            duration=2,
            windows=[dict(start=0, end=3)],
            phases=[dict(drain='hard'), dict(after=1, effect='down')],
            gate=['safe'],
        )
    )
    doc['domains']['pair'] = dict(links=['a2', 'a3'] if neighbor else 'a2')
    doc['health'] = dict(
        protect={
            'domains': 'pair',
            'require': dict(min_up=[dict(links='*', limit='100%')]),
            'counts': ['failures', 'maintenance'],
            'for': 4,
            'hold': 2,
            'phases': [dict(drain='soft')],
        }
    )
    doc['questions']['q'].update(
        maintenance=['os'], outages=[dict(failures='cut', start=2, end=9, notice=30)]
    )
    # Starting at 0 advances the drain from 6 to 5. Only a3 can still
    # carry traffic then, so including it forces a one-second wait.
    row = checked_run(n.build_model(doc))
    assert row.tasks[0]['end'] == (3 if neighbor else 2)
    if neighbor:
        reason = next(e['reason'] for e in row.events if e['kind'] == 'task_wait')
        assert reason['checks'][0]['at'] == 5
    else:
        assert sum(loss['volume'] for loss in row.loss) == 3 * 12


@pytest.mark.parametrize('old, automation', [(8, False), (8, True), (16, False)])
def test_a_rate_repair_on_a_down_link_keeps_another_jobs_only_window(old, automation):
    doc = paths(3, 36, 12)
    doc['demands']['d']['scale'] = dict(values=[1, 1], every=1, period=2)
    doc['physical'] = dict(
        west={},
        east={},
        red=dict(ends=['west', 'east']),
        blue=dict(ends=['west', 'east']),
    )
    for name, node in doc['network']['nodes'].items():
        node['location'] = 'west' if name == 'A' else 'east'
    links = doc['network']['links']
    links['a1']['capacity'] = old
    links['a2']['via'] = dict(red=1, blue=1)
    doc['failures'] = dict(
        bug=dict(links='a1', match=dict(capacity=old)), cut=dict(physical='red')
    )
    doc['campaigns'] = dict(patch=repair(dict(links='a1'), 'capacity', 12))
    doc['maintenance'] = dict(
        fix=dict(duration=2, phases=[], gate=['safe']),
        os=dict(
            select=dict(links='a3'),
            duration=1,
            phases=[dict(drain='soft')],
            windows=[dict(start=3, end=4)],
        ),
    )
    if automation:
        doc['health'] = dict(
            protect={
                'links': 'a1',
                'require': dict(min_up='100%'),
                'counts': ['failures'],
                'for': 40,
                'phases': [dict(drain='soft')],
            }
        )
    doc['questions']['q'].update(
        maintenance=['os'],
        campaigns=['patch'],
        outages=[
            {'failures': 'bug', 'start': 0, 'while': 'matches'},
            dict(failures='cut', start=0, end=30),
        ],
    )
    row = checked_run(n.build_model(doc))
    assert [
        (e['instant'], e['element']['task'][0])
        for e in row.events
        if e['kind'] == 'task_start'
    ] == [(2, 'fix'), (3, 'os')]
    # a2 carries six throughout. a3 leaves for one second before a1 returns.
    assert sum(loss['volume'] for loss in row.loss) == 3 * 18 + 30 + 8 * 6


@pytest.mark.parametrize(
    'drain, repairs, expected',
    [(False, True, [4]), (True, True, [0, 4]), (False, False, [0, 4])],
)
def test_a_live_installation_skips_the_drop_only_if_it_repairs_it(
    drain, repairs, expected
):
    doc = change(20, gate=True)
    doc['failures'] = dict(
        bug=dict(links='wire', effect='drop', match=dict(capacity=10))
    )
    doc['questions']['q']['outages'] = [
        {
            'failures': 'bug',
            'start': 0,
            **({'while': 'matches'} if repairs else {'end': 10}),
        }
    ]
    doc['domains']['ip']['drain'] = dict(soft=dict(metric=100))
    if drain:
        doc['maintenance']['tune']['phases'] = [dict(drain='soft')]
    calls = []
    solve(doc, lambda call: calls.append(call) or ())
    assert [t for call in calls for t, _ in call.states] == expected
