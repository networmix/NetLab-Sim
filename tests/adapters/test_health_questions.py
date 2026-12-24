"""Observations, withdrawals and unfinished work through authored time questions."""

import pytest

nm = pytest.importorskip('netlab_model')
from netlab_sim.frontend import run  # noqa: E402


def answer(doc, gate=None):
    model = nm.build_model(doc)
    request = nm.ask(model, 'q')
    result = run(request, gate=gate)
    (study,) = nm.attach(model, request, result).studies
    (row,) = study.runs
    return study.value('lost', 0), row


def network():
    return {
        'units': {'resolution': 1},
        'network': {
            'nodes': {'a': {}, 'b': {}},
            'links': {
                'ab': {
                    'ends': ['a', 'b'],
                    'links': {'line': {'count': 2, 'ends': ['a', 'b'], 'capacity': 10}},
                },
                'spare': {'ends': ['a', 'b'], 'capacity': 20, 'metric': 10},
            },
        },
        'rules': [
            {
                'nodes': '**',
                'set': {
                    'detection_time': 0,
                    'fib_update_time': 0,
                    'local_repair': True,
                },
            }
        ],
        'domains': {
            'net': {
                'nodes': '**',
                'spf_delay': 0,
                'forwarding': {'routing': 'shortest_paths', 'admission': 'none'},
                'drain': {'soft': {'metric': 100}, 'hard': 'exclude'},
            }
        },
        'health': {
            'lag': {
                'links': 'ab',
                'require': {'min_up': [{'links': '*', 'limit': '100%'}]},
                'for': 5,
                'phases': [{'drain': 'soft'}],
            }
        },
        'demands': {'d': {'source': 'a', 'destination': 'b', 'rate': 15}},
        'failures': {'cut': {'links': 'ab/line[1]'}},
        'questions': {
            'q': {
                'type': 'loss_over_time',
                'demands': 'd',
                'outages': [{'failures': 'cut', 'start': 1, 'end': 10}],
                'horizon': 12,
            }
        },
    }


def test_degraded_bundle():
    doc = network()
    lost, row = answer(doc)
    assert lost == 25
    assert row.health == (
        {
            'group': ('lag', 'links', 'ab'),
            'broken': ((1, 10),),
            'drained': ((6, 10, 0),),
        },
    )
    assert [e['kind'] for e in row.events] == [
        'outage_start',
        'health_broken',
        'health_phase',
        'outage_end',
        'health_restored',
        'health_end',
    ]
    del doc['health']
    assert answer(doc)[0] == 45


def test_down_then_drop_is_one_uninterrupted_failure_to_pass():
    doc = network()
    doc['network']['nodes']['r'] = {}
    links = doc['network']['links']
    del links['ab']
    for node in 'ab':
        links[node + 'r'] = {'ends': [node, 'r'], 'capacity': 20}
    doc['health'] = {
        'router': {
            'nodes': 'r',
            'require': {'min_passing': '100%'},
            'for': 300,
            'phases': [{'drain': 'hard'}],
        }
    }
    doc['failures'] = {
        'black': {'nodes': 'r'},
        'gray': {'nodes': 'r', 'effect': 'drop'},
    }
    doc['questions']['q'].update(
        horizon=306,
        outages=[
            dict(failures='black', start=0, end=299),
            dict(failures='gray', start=299, end=305),
        ],
    )
    lost, row = answer(doc)
    assert lost == 15
    assert row.health[0]['broken'] == ((0, 305),)
    assert row.health[0]['drained'] == ((300, 305, 0),)
    del doc['health']
    assert answer(doc)[0] == 90


def nights():
    doc = network()
    del doc['health'], doc['failures']
    doc['network']['links'] = {
        name: {'ends': ['a', 'b'], 'capacity': 10, 'attrs': {'i': i}}
        for i, name in enumerate(('first', 'second'))
    }
    doc['demands']['d']['rate'] = 8
    doc['domains']['pair'] = {'links': '*', 'max_unavailable': {'links': 1}}
    doc['maintenance'] = {
        'os': {
            'select': {'links': '*'},
            'order': ['attrs.i'],
            'duration': 3600,
            'phases': [{'drain': 'hard'}],
            'windows': [{'start': 0, 'end': 3600, 'period': 86400}],
        }
    }
    question = doc['questions']['q']
    del question['outages']
    question.update(maintenance=['os'], horizon=90001)
    return doc


def test_next_whole_window():
    lost, row = answer(nights())
    assert lost == 0
    assert row.tasks == (
        {'plan': 'os', 'done': 2, 'not_started': 0, 'not_finished': 0, 'end': 90000},
    )
    assert [
        (e['kind'], e['instant']) for e in row.events if e['kind'] != 'task_wait'
    ] == [
        ('task_start', 0),
        ('task_end', 3600),
        ('task_start', 86400),
        ('task_end', 90000),
    ]


def test_disputed_order_keeps_prefix_and_counts_both_tasks():
    doc = nights()
    plan = doc['maintenance']['os']
    del plan['order']
    plan['windows'] = [{'start': 10, 'end': 3610}]
    _, row = answer(doc)
    assert row.run['status'] == 'disputed'
    assert row.covered == (0, 10)
    assert row.run['reason'] == {
        'kind': 'order',
        'instant': 10,
        'members': (('os', 'links', 'first'), ('os', 'links', 'second')),
    }
    assert row.tasks == (
        {'plan': 'os', 'done': 0, 'not_started': 2, 'not_finished': 0, 'end': None},
    )
    # Neither task started before the dispute, and both are reported where coverage ends.
    assert [(e['instant'], e['kind']) for e in row.events] == [
        *[(0, 'task_wait')] * 2,
        *[(10, 'task_never_started')] * 2,
    ]


def test_two_down_spines_leave_four_of_six_members_up():
    doc = network()
    doc['network'] = {
        'nodes': {
            'a': {},
            'b': {},
            'fa': {'count': 4},
            'fb': {'count': 4},
            'plane': {'count': 4, 'nodes': {'spine': {'count': 4}}},
        },
        'links': {
            'af': {'ends': ['a', 'fa'], 'capacity': 1000},
            'bf': {'ends': ['b', 'fb'], 'capacity': 1000},
            'ua': {'ends': ['fa[$k]', 'plane[$k]/spine'], 'capacity': 80},
            'ub': {'ends': ['fb[$k]', 'plane[$k]/spine'], 'capacity': 80},
        },
    }
    doc['domains']['planes'] = {
        'max_unavailable': {'domains': 1},
        'domains': {
            'plane': {
                'expand': {'vars': [{'k': [1, 2, 3, 4]}]},
                'nodes': ['fa[$k]', 'fb[$k]', 'plane[$k]/spine'],
            }
        },
    }
    doc['health'] = {
        'plane': {
            'domains': 'planes/plane',
            'require': {'min_up': [{'nodes': '**', 'limit': '75%'}]},
            'for': 60,
            'respect_limits': 'planes',
            'phases': [{'drain': 'soft'}],
        }
    }
    doc['demands']['d']['rate'] = 960
    doc['failures'] = {'two': {'nodes': 'plane[1]/spine[1..2]', 'any': 2}}
    doc['questions']['q'].update(
        horizon=600, outages=[dict(failures='two', start=0, end=600)]
    )
    lost, row = answer(doc)
    assert lost == 4800
    assert row.health[0]['broken'] == ((0, 600),)
    assert row.health[0]['drained'] == ((60, 600, 0),)
    del doc['health']
    assert answer(doc)[0] == 48000


def test_changed_offer_rounds_once_without_mutating_the_baseline():
    from fractions import Fraction

    from netlab_sim._adapter import ModelNetwork

    doc = network()
    del doc['health'], doc['failures'], doc['questions']['q']['outages']
    doc['units']['resolution'] = 2
    doc['network']['nodes']['c'] = {}
    doc['network']['links']['ac'] = {'ends': ['a', 'c'], 'capacity': 10}
    doc['demands']['d'].update(destination=['b', 'c'], mode='pairwise')
    model = nm.build_model(doc)
    baseline = ModelNetwork(nm.ask(model, 'q'))
    drawn = baseline.with_amounts((Fraction(49, 4),))
    assert [f.units for f in drawn.flows] == [4, 3]
    assert [f.units for f in baseline.flows] == [4, 4]
    assert [drawn.network.state.demands[f.id].rate for f in drawn.flows] == [4, 3]
    assert [baseline.network.state.demands[f.id].rate for f in baseline.flows] == [4, 4]


def test_one_offer_per_run_even_across_outages():
    from math import ceil

    from netlab_sim.frontend import Outputs

    doc = network()
    del doc['health']
    doc['demands']['d']['scale'] = {
        'distribution': 'lognormal',
        'mean': 1,
        'sigma': 0.3,
    }
    doc['questions']['q'].update(iterations=6, seed=11)
    model = nm.build_model(doc)
    request = nm.ask(model, 'q')
    result = run(request, outputs=Outputs(delivery=True))
    (study,) = nm.attach(model, request, result).studies
    offers = []
    for i, row in enumerate(study.runs):
        (amount,) = request.run_amounts(0, i)
        offers.append(ceil(amount))
        assert {r['offered'] for r in row.delivery} == {ceil(amount)}
        assert row.loss[0]['volume'] == 9 * max(0, ceil(amount) - 10) + 3 * max(
            0, ceil(amount) - 20
        )
    assert len(set(offers)) > 1


def test_health_gate_rechecks_a_shutdown_and_finishes_after_it_commits():
    doc = nights()
    doc['domains']['pair'].pop('max_unavailable')
    doc['health'] = {
        'alive': {
            'domains': 'pair',
            'require': {'min_up': [{'links': '*', 'limit': 1}]},
        }
    }
    doc['maintenance'] = {
        'os': {
            'select': {'links': 'first'},
            'duration': 6,
            'gate': ['alive'],
            'phases': [
                {'drain': 'soft'},
                {'after': 2, 'effect': 'down'},
                {'after': 5, 'drain': 'soft'},
            ],
        }
    }
    doc['failures'] = {'other': {'links': 'second'}}
    doc['questions']['q'].update(
        horizon=12,
        outages=[dict(failures='other', start=a, end=b) for a, b in [(1, 4), (7, 8)]],
    )
    lost, row = answer(doc)
    assert lost == 8
    assert row.health == (
        {'group': ('alive', 'domains', 'pair'), 'broken': ((7, 8),), 'drained': ()},
    )
    tasks = [e for e in row.events if e['kind'].startswith('task_')]
    assert [(e['instant'], e['kind']) for e in tasks] == [
        (0, 'task_start'),
        (2, 'task_return'),
        (4, 'task_start'),
        (6, 'task_phase'),
        (9, 'task_phase'),
        (10, 'task_end'),
    ]
    assert tasks[1]['reason'] == dict(
        kind='health',
        policy='alive',
        group=('alive', 'domains', 'pair'),
        at=2,
        bound='min_up',
        index=0,
        value=0,
        limit=1,
    )
    assert row.tasks[0]['end'] == 10


@pytest.mark.parametrize('duration', [10, 60])
def test_repair_avoids_a_dispute_that_only_the_projection_saw(duration):
    from copy import deepcopy

    doc = network()
    links = doc['network']['links']
    links['cd'] = deepcopy(links['ab'])
    doc['domains']['teams'] = {
        'max_unavailable': {'domains': 1},
        'domains': {'west': {'links': 'ab/line'}, 'east': {'links': 'cd/line'}},
    }
    doc['health'] = {
        'protect': {
            'domains': 'teams/*',
            'require': {'min_up': [{'links': '**', 'limit': '100%'}]},
            'for': 60,
            'respect_limits': 'teams',
            'phases': [{'drain': 'soft'}],
        }
    }
    doc['failures']['second'] = {'links': 'cd/line[1]'}
    doc['questions']['q'].update(
        horizon=100,
        maintenance=['work'],
        outages=[dict(failures=f, start=1, end=30) for f in doc['failures']],
    )
    doc['questions']['safe'] = {
        'questions': {'up': {'type': 'placement', 'demands': 'd', 'max_loss': 0}}
    }
    doc['maintenance'] = {
        'work': {
            'select': {'links': 'spare'},
            'duration': duration,
            'phases': [{'drain': 'hard'}],
            'windows': [{'start': 10, 'end': 90}],
            'gate': ['safe'],
        }
    }
    _, row = answer(doc, gate=lambda call: ())
    assert row.run['status'] == 'converged'
    assert row.covered == (0, 100)
    if duration == 10:
        assert row.tasks[0]['end'] == 20
        assert [e['instant'] for e in row.events if e['kind'] == 'task_start'] == [10]
        assert all(e.get('reason', {}).get('kind') != 'order' for e in row.events)
        assert all(not group['drained'] for group in row.health)
        return
    assert row.tasks[0]['end'] == 90
    assert [e['instant'] for e in row.events if e['kind'] == 'task_start'] == [30]
    (wait,) = [e for e in row.events if e['kind'] == 'task_wait' and e['instant'] == 10]
    assert wait['reason'] == {
        'kind': 'order',
        'at': 61,
        'members': (
            ('protect', 'domains', 'teams/east'),
            ('protect', 'domains', 'teams/west'),
        ),
    }
    assert all(not group['drained'] for group in row.health)


def test_return_without_another_start_is_pending_at_the_horizon():
    doc = network()
    doc['health']['lag'] = {
        'links': 'ab',
        'require': {'min_up': [{'links': '*', 'limit': 1}]},
    }
    doc['maintenance'] = {
        'os': {
            'select': {'links': 'ab/line[2]'},
            'duration': 9,
            'phases': [{'drain': 'soft'}, {'after': 2, 'effect': 'down'}],
            'gate': ['lag'],
        }
    }
    q = doc['questions']['q']
    q['maintenance'] = ['os']
    q['outages'][0]['end'] = 30
    _, row = answer(doc)
    assert [
        (e['instant'], e['kind']) for e in row.events if 'task' in e['element']
    ] == [
        (0, 'task_start'),
        (2, 'task_return'),
        (12, 'task_never_started'),
    ]
    assert row.tasks == (
        {'plan': 'os', 'done': 0, 'not_started': 1, 'not_finished': 0, 'end': None},
    )


@pytest.mark.parametrize('first_outage', [False, True])
def test_work_at_the_previous_repair_keeps_the_bundle_clock(first_outage):
    doc = network()
    links = ['ab/l1', 'ab/l2']
    doc['network']['links']['ab']['links'] = {
        f'l{i}': dict(ends=['a', 'b'], capacity=10, attrs={'i': i}) for i in (1, 2)
    }
    doc['domains']['pair'] = {'links': links, 'max_unavailable': {'links': 1}}
    doc['health']['lag']['for'] = 12
    doc['maintenance'] = {
        'os': {
            'select': {'links': links[1:] if first_outage else links},
            'duration': 9,
            'phases': [{'effect': 'down'}],
            'order': ['attrs.i'],
        }
    }
    doc['failures']['cut']['links'] = links[0]
    q = doc['questions']['q']
    q.update(maintenance=['os'], horizon=30)
    if first_outage:
        q['outages'] = [dict(failures='cut', start=0, end=9)]
    else:
        del q['outages']
    lost, row = answer(doc)
    assert lost == 12 * (15 - 10)
    assert row.health[0]['broken'] == ((0, 18),)
    assert row.health[0]['drained'] == ((12, 18, 0),)


def cables(**plans):
    """A link with one circuit on each of two cables, work on them and a spare link."""
    doc = network()
    doc['physical'] = {
        'x': {},
        'y': {},
        **{
            f'c{i}': {'ends': ['x', 'y'], 'length': 1, 'attrs': {'turn': i}}
            for i in (1, 2)
        },
    }
    doc['network']['nodes'] = {'a': {'location': 'x'}, 'b': {'location': 'y'}}
    doc['network']['links']['ab'] = {
        'ends': ['a', 'b'],
        'capacity': 20,
        'via': {'c1': 1, 'c2': 1},
    }
    doc['health'] = {'alive': {'links': 'ab', 'require': {'min_up': '100%'}}}
    doc['demands']['d']['rate'] = 10
    doc['maintenance'] = plans
    del doc['failures'], doc['questions']['q']['outages']
    doc['questions']['q'].update(maintenance=list(plans), horizon=100)
    return doc


def starts(row):
    return [
        (e['element']['task'][2], e['instant'])
        for e in row.events
        if e['kind'] == 'task_start'
    ]


DOWN = [{'effect': 'down'}]


@pytest.mark.parametrize(
    'phases, at', [(DOWN, 0), ([{'drain': 'soft'}, {'after': 2, 'effect': 'down'}], 2)]
)
def test_gate_refuses_the_work_that_breaks_a_group_only_with_another(phases, at):
    dig = {
        'select': {'physical': ['c1', 'c2']},
        'order': ['attrs.turn'],
        'duration': 10,
        'phases': phases,
        'gate': ['alive'],
    }
    _, row = answer(cables(dig=dig))
    # Either cable alone leaves the link a circuit, so c2 waits for c1 only.
    assert starts(row) == [('c1', 0), ('c2', 10)]
    assert row.health[0]['broken'] == ()
    wait = next(e for e in row.events if e['kind'] == 'task_wait')
    assert wait['reason'] == dict(
        kind='health',
        policy='alive',
        group=('alive', 'links', 'ab'),
        at=at,
        bound='min_up',
        index=0,
        value=0,
        limit=1,
    )
    del dig['gate']
    _, row = answer(cables(dig=dig))
    assert starts(row) == [('c1', 0), ('c2', 0)]
    assert row.health[0]['broken'] == ((at, 10),)


def test_gate_refuses_work_that_would_keep_a_group_broken_after_the_others():
    def dig(cable, duration, **plan):
        return {
            'select': {'physical': cable},
            'duration': duration,
            'phases': DOWN,
            **plan,
        }

    late = {'windows': [{'start': 5, 'end': 90}], 'gate': ['alive']}
    _, row = answer(
        cables(first=dig('c1', 40), second=dig('c2', 10), third=dig('c2', 20, **late))
    )
    # At 5 the link is down already, for c1 and c2. It returns at 10 unless c2 stays.
    assert starts(row) == [('c1', 0), ('c2', 0), ('c2', 40)]
    assert row.health[0]['broken'] == ((0, 10),)


def test_work_beside_the_gated_group_is_not_held_by_its_failure():
    dig = {
        'select': {'physical': 'c1'},
        'duration': 20,
        'phases': DOWN,
        'gate': ['alive'],
    }
    side = {'select': {'physical': 'c3'}, 'duration': 95, 'phases': DOWN}
    doc = cables(side=side, dig=dig)
    doc['physical']['c3'] = {'ends': ['x', 'y'], 'length': 1}
    doc['health']['alive'] = {'links': '*', 'require': {'min_up': '100%'}}
    doc['network']['links']['spare']['via'] = 'c3'
    _, row = answer(doc)
    assert starts(row) == [('c1', 0), ('c3', 0)]


def test_stopped_run_reports_the_work_still_under_way():
    doc = nights()
    doc['network']['links'] = {
        name: {'ends': ['a', 'b'], 'capacity': 10}
        for name in ('long', 'short', 'one', 'two', 'spare')
    }
    doc['domains']['pair']['max_unavailable'] = {'links': 2}
    drain = [{'drain': 'hard'}]
    doc['maintenance'] = {
        'long': {'select': {'links': 'long'}, 'duration': 50, 'phases': drain},
        'short': {'select': {'links': 'short'}, 'duration': 10, 'phases': drain},
        'rivals': {
            'select': {'links': ['one', 'two']},
            'duration': 5,
            'phases': drain,
            'windows': [{'start': 10, 'end': 90}],
        },
    }
    doc['questions']['q'].update(maintenance=['long', 'short', 'rivals'], horizon=100)
    _, row = answer(doc)
    assert (row.run['status'], row.covered) == ('disputed', (0, 10))
    # The work of [0, 10) is done where coverage ends, which no event can say.
    assert {
        e['element']['task'][2]: e['kind'] for e in row.events if e['instant'] == 10
    } == {
        'long': 'task_still_running',
        'one': 'task_never_started',
        'two': 'task_never_started',
    }
    assert [(t['plan'], t['done'], t['end']) for t in row.tasks] == [
        ('long', 0, None),
        ('rivals', 0, None),
        ('short', 1, 10),
    ]


def test_gate_retries_at_the_peak_end_minus_the_third_health_phase(monkeypatch):
    from netlab_sim._adapter import ModelNetwork

    solve = pytest.importorskip('ngraph.frontend').run
    doc = network()
    doc['domains']['net']['drain']['soft']['metric'] = 5
    doc['health']['lag'].update(
        {
            'for': 0,
            'phases': [
                {'drain': 'soft'},
                {'after': 2, 'drain': 'hard'},
                {'after': 10, 'drain': 'soft'},
            ],
        }
    )
    doc['demands']['night'] = {**doc['demands']['d'], 'rate': 8}
    doc['maintenance'] = {
        'os': {
            'select': {'links': 'ab/line[1]'},
            'duration': 14,
            'phases': [{'effect': 'down'}],
            'gate': ['safe'],
            'windows': [{'start': 0, 'end': 16.5}],
        }
    }
    doc['questions'] = {
        'q': {
            'type': 'loss_over_time',
            'demands': 'night',
            'horizon': 40,
            'maintenance': ['os'],
        }
    }
    for name, demand in [('safe', 'd'), ('calm', 'night')]:
        load = {'type': 'placement', 'demands': demand, 'max_loss': 0}
        doc['questions'][name] = {'questions': {'load': load}}
    model = nm.build_model(doc)
    schedule = ModelNetwork.schedule

    def prepare(self, *args):
        queue = schedule(self, *args)
        queue.operations.next_gate_change = lambda names, at: next(
            (b for b in (5, 12) if b > at), None
        )
        return queue

    def gate(call):
        for at, case in call.states:
            name = 'safe/load' if 5 <= at < 12 else 'calm/load'
            question = nm.ask(model, name, base=case)
            result = nm.attach(model, question, solve(question, workers=1))
            if result.verdict == 'violated':
                return (
                    {**nm.gate_violations(result), 'question': 'safe/load', 'at': at},
                )
        return ()

    monkeypatch.setattr(ModelNetwork, 'schedule', prepare)
    row = run(nm.ask(model, 'q'), gate=gate).studies[0].runs[0]
    # The hard drain must cover [5, 12) and the work must finish by 16.5.
    assert [
        (e['instant'], e['kind'])
        for e in row.events
        if e['kind'] in ('task_start', 'task_end')
    ] == [(2, 'task_start'), (16, 'task_end')]


@pytest.mark.parametrize(('profile', 'end'), [(False, 20), (True, 20), (True, 4.5)])
def test_start_reopens_an_earlier_gate_at_the_same_instant(profile, end):
    solve = pytest.importorskip('ngraph.frontend').run
    doc = network()
    doc['network']['links']['spare']['capacity'] = 14
    doc['domains']['net']['drain']['soft']['metric'] = 5
    doc['health']['lag'].update({'for': 0, 'phases': [{'drain': 'hard'}]})
    doc['demands']['d']['rate'] = 9
    scale = {'values': [1.4, 0.5, 1], 'every': 2, 'period': 6} if profile else 1.4
    doc['demands']['g'] = {**doc['demands']['d'], 'rate': 10, 'scale': scale}
    doc['maintenance'] = {
        'os': {
            'select': {'links': 'ab/line[1]'},
            'duration': 3,
            'phases': [{'drain': 'soft'}, {'after': 2, 'effect': 'down'}],
            'gate': ['safe'],
            'windows': [{'start': 0, 'end': end}],
        },
        'fw': {
            'select': {'links': 'ab/line[2]'},
            'duration': 4,
            'phases': [{'effect': 'down'}],
            'gate': ['safe'],
        },
    }
    doc['questions']['safe'] = {
        'questions': {'load': {'type': 'placement', 'demands': 'g', 'max_loss': 3}}
    }
    doc['questions']['q'].update(outages=[], horizon=20, maintenance=['os', 'fw'])
    model = nm.build_model(doc)

    def gate(call):
        for at, case in call.states:
            clock = {'at': at} if profile else {}
            q = nm.ask(model, 'safe/load', base=case, **clock)
            result = nm.attach(model, q, solve(q, workers=1))
            if result.verdict == 'violated':
                return (
                    {**nm.gate_violations(result), 'question': 'safe/load', 'at': at},
                )
        return ()

    request = nm.ask(model, 'q')
    row = nm.attach(model, request, run(request, gate=gate)).studies[0].runs[0]
    # The first cable alone loses 14 - 10 > 3. Taking the second one
    # down immediately withdraws the bundle and the spare carries all 14.
    assert [
        (e['instant'], e['kind'], e['element']['task'][0])
        for e in row.events
        if 'task' in e['element']
    ] == [
        (0, 'task_wait', 'os'),
        (0, 'task_start', 'fw'),
        (0, 'task_start', 'os'),
        (2, 'task_phase', 'os'),
        (3, 'task_end', 'os'),
        (4, 'task_end', 'fw'),
    ]
    assert row.loss[0]['volume'] == 0
