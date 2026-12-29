"""Public time load series with hand-derived readings and coverage."""

from copy import deepcopy
from fractions import Fraction

import pytest

from netlab_sim import frontend
from netlab_sim.frontend import Outputs, run
from tests.adapters.test_model_frontend import (  # noqa: I001
    model_document,
    n,
    with_fault,
)


def attached(doc, *, selection=True, question='time', **options):
    model = n.build_model(doc)
    request = n.ask(model, question)
    result = run(request, outputs=Outputs(loads=selection), **options)
    return n.attach(model, request, result)


def rows(study, run_index=-1):
    (roster,) = study.scopes
    (series,) = study.runs[run_index].loads
    assert roster.scope == series.scope == ('domain', 'net')
    assert all(
        isinstance(interval, n.LoadInterval)
        and all(type(value) in (int, Fraction) for value in interval)
        for direction in series.directions
        for interval in direction
    )
    return dict(zip(roster.directions, series.directions, strict=True))


def test_diamond_and_blueprint_readings():
    flat = with_fault(model_document(time='ms', horizon=100, fib=50), 'B-D')
    expected = {
        ('A-B', 'A', 'B'): ((0, 50, 5, 11), (50, 100, 0, 11)),
        ('A-C', 'A', 'C'): ((0, 50, 5, 11), (50, 100, 10, 11)),
        ('B-D', 'B', 'D'): ((0, 100, 0, 0),),
        ('C-D', 'C', 'D'): ((0, 50, 5, 11), (50, 100, 10, 11)),
    }
    reverse = {(link, to_, from_): ((0, 100, 0, 11),) for link, from_, to_ in expected}
    control = {key: ((0, 100, 5, 11),) for key in expected} | reverse
    cut = expected | reverse | {('B-D', 'D', 'B'): ((0, 100, 0, 0),)}
    blueprint = deepcopy(flat)
    blueprint['blueprints'] = {'Wire': {'capacity': 11}}
    for link in blueprint['network']['links'].values():
        del link['capacity']
        link['blueprint'] = 'Wire'
    flat_model, blueprint_model = (n.build_model(doc) for doc in (flat, blueprint))
    assert n.view_digest(flat_model) == n.view_digest(blueprint_model)
    for model, origin in (
        (flat_model, ('network', 'links', 'A-C', 'capacity')),
        (blueprint_model, ('blueprints', 'Wire', 'capacity')),
    ):
        (link,) = model.links.rows(('A-C',))
        (node,) = model.nodes.rows(('A',))
        assert model.link_capacity_place(link, node).key_path == origin
    provenance = []
    for doc in (flat, blueprint):
        answer = attached(doc)
        (study,) = answer.studies
        assert answer.load_size_limit is None and study.load_basis == 'traffic'
        assert study.scopes == (
            n.LoadRoster(
                ('domain', 'net'),
                tuple(n.LoadDirection(*key) for key in sorted(control)),
            ),
        )
        assert rows(study, 0) == control
        assert rows(study) == cut
        assert study.runs[-1].loss[0]['volume'] == 250
        series = rows(study)['A-C', 'A', 'C']
        assert [
            next((value for start, end, value, _ in series if start <= at < end), None)
            for at in (49, 50, 100)
        ] == [5, 10, None]
        provenance.append(study.runs[-1].context['model']['document_digest'])
    assert provenance[0] != provenance[1]

    (selected,) = attached(flat, selection=('A-C',)).studies
    assert rows(selected) == {
        ('A-C', 'A', 'C'): cut['A-C', 'A', 'C'],
        ('A-C', 'C', 'A'): cut['A-C', 'C', 'A'],
    }


def fullest_of(loads):
    """The rows of the fullest direction, read from the loads of all directions."""
    cuts = sorted({at for row in loads.values() for one in row for at in one[:2]})
    found = []
    for start, end in zip(cuts, cuts[1:], strict=False):
        shares = {
            key: (Fraction(value, capacity), value, capacity)
            for key, row in loads.items()
            for since, until, value, capacity in row
            if since <= start < until and capacity
        }
        reading = {}
        if shares:
            most = max(shares.values())[0]
            tied = sorted(key for key, one in shares.items() if one[0] == most)
            _, value, capacity = shares[tied[0]]
            reading = {
                'direction': dict(zip(('link', 'from'), tied[0], strict=False)),
                'load': value,
                'capacity': capacity,
                'ties': len(tied) - 1,
            }
        if found and {**found[-1], 'interval': None} == {**reading, 'interval': None}:
            found[-1]['interval'] = found[-1]['interval'][0], end
        else:
            found.append({**reading, 'interval': (start, end)})
    return tuple(found)


def test_the_fullest_direction_of_every_interval_needs_no_load_series():
    diamond = with_fault(model_document(time='ms', horizon=100, fib=50), 'B-D')
    model = n.build_model(diamond)
    request = n.ask(model, 'time')
    (study,) = run(request, outputs=Outputs(fullest=True)).studies
    # The demand of 10 leaves two equal routes of capacity 11 for one of them.
    assert study.runs[-1].fullest == (
        {
            'interval': (0, 50),
            'direction': {'link': 'A-B', 'from': 'A'},
            'load': 5,
            'capacity': 11,
            'ties': 2,
        },
        {
            'interval': (50, 100),
            'direction': {'link': 'A-C', 'from': 'A'},
            'load': 10,
            'capacity': 11,
            'ties': 1,
        },
    )
    assert study.runs[-1].loads is None
    (bare,) = run(request).studies
    assert bare.runs[-1].fullest is None

    outage = model_document(('A-B',), time='ms', horizon=100, fib=50, capacity=100)
    outage['failures'] = {'cut': {'links': 'A-B'}}
    outage['demands'] = {'d': {'source': 'A', 'destination': 'B', 'rate': 30}}
    outage['questions']['time']['outages'] = [
        {'failures': 'cut', 'start': 20, 'end': 80}
    ]
    for doc in (diamond, outage):
        model = n.build_model(doc)
        request = n.ask(model, 'time')
        result = run(request, outputs=Outputs(loads=True, fullest=True))
        answer = n.attach(model, request, result)
        (study,) = answer.studies
        for i, one in enumerate(study.runs):
            assert one.fullest == fullest_of(rows(study, i))
        # The document repeats the check of these rows against the load series.
        n.project_answers(model, [answer], versions={'netlab-sim': 'sim'})
    # While the only link is down, no direction has any capacity.
    assert any('direction' not in row for row in study.runs[-1].fullest)


@pytest.mark.parametrize('name', ['A-B', 'Z'])
def test_a_name_does_not_decide_whether_a_shared_maximum_is_accepted(name):
    """C-D and E-F take turns to be as full as the third link, which is so all the time."""
    doc = model_document(
        ('C-D', 'E-F'),
        time='ms',
        horizon=100,
        fib=50,
        capacity=10,
        demands={
            'fixed': {'source': 'A', 'destination': 'B', 'rate': 6},
            'first': {'source': 'C', 'destination': 'D', 'rate': 6},
            'last': {'source': 'E', 'destination': 'F', 'rate': 6},
        },
    )
    doc['network']['nodes'] |= {'A': {}, 'B': {}}
    doc['network']['links'][name] = {'ends': ['A', 'B'], 'capacity': 10, 'metric': 1}
    doc['demands']['first']['scale'] = {'values': [1, 0], 'every': 50}
    doc['demands']['last']['scale'] = {'values': [0, 1], 'every': 50}
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    result = run(request, outputs=Outputs(loads=True, fullest=True))
    answer = n.attach(model, request, result)
    n.project_answers(model, [answer], versions={'netlab-sim': 'sim'})
    (study,) = answer.studies
    (one,) = study.runs
    assert one.fullest == fullest_of(rows(study))
    # A row names the first of the equal directions, so only one of the names keeps one row.
    assert [row['ties'] for row in one.fullest] == ([1] if name == 'A-B' else [1, 1])


@pytest.mark.parametrize('row', [1, 2])
@pytest.mark.parametrize(
    ('loads', 'change', 'accepted'),
    [(True, -1, False), (True, 1, False), (('A-B', 'C-D'), 1, True)],
)
def test_the_number_of_equal_directions_is_checked_where_all_loads_are_known(
    row, loads, change, accepted
):
    """Two links are as full, at 60% and then at 30%. Without traffic all six directions are."""
    doc = model_document(
        ('A-B', 'C-D', 'E-F'),
        time='ms',
        horizon=100,
        fib=50,
        capacity=10,
        demands={
            name: {
                'source': name[0],
                'destination': name[2],
                'rate': 3,
                'scale': {'values': [2, 1, 0, 0], 'every': 25},
            }
            for name in ('A-B', 'C-D')
        },
    )
    model = n.build_model(doc)
    request = n.ask(model, 'time')

    def answered():
        return run(request, outputs=Outputs(loads=loads, fullest=True))

    result = answered()
    document = n.project_answers(
        model, [n.attach(model, request, result)], versions={'netlab-sim': 'sim'}
    )
    n.build_answers(document, model=model)
    (one,) = result.studies[0].runs
    assert [each['ties'] for each in one.fullest] == [1, 1, 5]
    one.fullest[row]['ties'] += change
    (stated,) = document['answers'][0]['result']['studies'][0]['runs']
    stated['fullest'][row]['ties'] += change
    if accepted:
        n.attach(model, request, result)
        n.build_answers(document, model=model)
        return
    with pytest.raises(ValueError, match='directions with this share'):
        n.attach(model, request, result)
    with pytest.raises(ValueError, match='directions with this share'):
        n.build_answers(document, model=model)


def test_the_fullest_direction_of_an_expanded_link_names_both_ends():
    doc = model_document(time='ms', horizon=100, fib=50)
    doc['network']['nodes']['E'] = {}
    doc['network']['links']['A-B']['ends'] = ['A', ['B', 'E']]
    (study,) = run(
        n.ask(n.build_model(doc), 'time'), outputs=Outputs(fullest=True)
    ).studies
    (row,) = study.runs[0].fullest
    assert row['direction'] == {'link': 'A-B', 'from': 'A', 'to': 'B'}


def test_parallel_links_and_unchanged_unrelated_direction():
    doc = model_document(
        ('A-B-1', 'A-B-2', 'B-C'),
        time='ms',
        horizon=100,
        fib=50,
        capacity=100,
        demands={
            'large': {'source': 'A', 'destination': 'B', 'rate': 150},
            'small': {'source': 'B', 'destination': 'C', 'rate': 30},
        },
    )
    (study,) = attached(with_fault(doc, 'A-B-1')).studies
    assert rows(study, 0) == {
        ('A-B-1', 'A', 'B'): ((0, 100, 75, 100),),
        ('A-B-1', 'B', 'A'): ((0, 100, 0, 100),),
        ('A-B-2', 'A', 'B'): ((0, 100, 75, 100),),
        ('A-B-2', 'B', 'A'): ((0, 100, 0, 100),),
        ('B-C', 'B', 'C'): ((0, 100, 30, 100),),
        ('B-C', 'C', 'B'): ((0, 100, 0, 100),),
    }
    assert rows(study) == {
        ('A-B-1', 'A', 'B'): ((0, 100, 0, 0),),
        ('A-B-1', 'B', 'A'): ((0, 100, 0, 0),),
        ('A-B-2', 'A', 'B'): ((0, 50, 75, 100), (50, 100, 100, 100)),
        ('A-B-2', 'B', 'A'): ((0, 100, 0, 100),),
        ('B-C', 'B', 'C'): ((0, 100, 30, 100),),
        ('B-C', 'C', 'B'): ((0, 100, 0, 100),),
    }


def test_half_quantum_priorities_and_partial_capacity():
    doc = model_document(
        ('A-B',),
        time='ms',
        horizon=100,
        fib=50,
        capacity=5,
        resolution=0.5,
        demands={
            'high': {'source': 'A', 'destination': 'B', 'rate': 1.5, 'priority': 0},
            'low': {'source': 'A', 'destination': 'B', 'rate': 3, 'priority': 1},
        },
    )
    doc['physical'] = {
        'here': {},
        'there': {},
        'p': {'ends': ['here', 'there']},
        'q': {'ends': ['here', 'there']},
    }
    doc['network']['nodes']['A']['location'] = 'here'
    doc['network']['nodes']['B']['location'] = 'there'
    doc['network']['links']['A-B']['via'] = {'p': 1, 'q': 1}
    doc['failures'] = {'cut': {'physical': 'p'}}
    doc['questions']['time']['outages'] = [{'failures': 'cut', 'start': 20, 'end': 80}]
    answer = attached(doc)
    assert answer.q == Fraction(1, 2)
    (study,) = answer.studies
    half = Fraction(5, 2)
    offer = Fraction(9, 2)
    assert rows(study) == {
        ('A-B', 'A', 'B'): (
            (0, 20, offer, 5),
            (20, 80, half, half),
            (80, 100, offer, 5),
        ),
        ('A-B', 'B', 'A'): ((0, 20, 0, 5), (20, 80, 0, half), (80, 100, 0, 5)),
    }
    assert {row['leaf']['demand']: row['volume'] for row in study.runs[0].loss} == {
        'high': 0,
        'low': 120,
    }


def discarded_demand_document(failure, start=7, end=12):
    doc = model_document(
        ('A-B',),
        time='ms',
        horizon=50,
        fib=2,
        capacity=8,
        resolution=0.5,
        demands={'self': {'source': 'A', 'destination': 'A', 'rate': 1}},
    )
    doc['failures'] = {'cut': failure}
    doc['questions']['time']['outages'] = [
        {'failures': 'cut', 'start': start, 'end': end}
    ]
    return doc


@pytest.mark.parametrize(
    'failure,budget,expected',
    [
        ({'links': 'A-B'}, None, ((0, 7, 0, 8), (7, 12, 0, 0), (12, 50, 0, 8))),
        ({'nodes': 'A'}, None, ((0, 7, 0, 8), (7, 12, 0, 0), (12, 50, 0, 8))),
        ({'links': 'A-B'}, 6, ((0, 7, 0, 8), (7, 9, 0, 0))),
    ],
)
def test_discarded_demand_outage_and_repair(failure, budget, expected):
    doc = discarded_demand_document(failure)
    assert n.ask(n.build_model(doc), 'time').pairs.reasons == ('self_pair',)
    (study,) = attached(doc, event_budget=budget).studies
    (run_result,) = study.runs
    assert run_result.covered == (0, expected[-1][1])
    assert run_result.run['status'] == (
        'converged' if budget is None else 'budget_exceeded'
    )
    assert run_result.convergence == (
        {'stable_from': 14, 'last_fib_update': 14}
        if budget is None
        else {'reason': 'budget_exceeded'}
    )
    assert [event['instant'] for event in run_result.events] == (
        [7, 12] if budget is None else [7]
    )
    assert rows(study) == {('A-B', 'A', 'B'): expected, ('A-B', 'B', 'A'): expected}


def test_discarded_demand_with_partial_and_full_physical_outages():
    doc = discarded_demand_document({'physical': 'p'}, 4, 25)
    doc['units']['resolution'] = 0.25
    doc['physical'] = {
        'here': {},
        'there': {},
        'p': {'ends': ['here', 'there']},
        'q': {'ends': ['here', 'there']},
    }
    doc['network']['nodes']['A']['location'] = 'here'
    doc['network']['nodes']['B']['location'] = 'there'
    doc['network']['links']['A-B'].update(capacity=7.75, via={'p': 1, 'q': 2})
    doc['failures']['full'] = {'links': 'A-B'}
    doc['questions']['time']['outages'].append(
        {'failures': 'full', 'start': 7, 'end': 12}
    )
    (study,) = attached(doc).studies
    expected = (
        (0, 4, 0, Fraction(31, 4)),
        (4, 7, 0, 5),
        (7, 12, 0, 0),
        (12, 25, 0, 5),
        (25, 50, 0, Fraction(31, 4)),
    )
    assert rows(study) == {('A-B', 'A', 'B'): expected, ('A-B', 'B', 'A'): expected}


@pytest.mark.parametrize('selection', [False, True])
@pytest.mark.parametrize('end', [12, 50])
def test_discarded_demand_peak_with_link_down_from_zero(selection, end):
    doc = discarded_demand_document({'links': 'A-B'}, 0, end)
    (study,) = attached(doc, selection=selection).studies
    (run_result,) = study.runs
    assert run_result.covered == (0, 50)
    if end == 50:
        assert run_result.peak is None
    else:
        assert run_result.peak == {
            'start': 12,
            'utilization': 0,
            'directions': ({'link': 'A-B', 'from': 'A'}, {'link': 'A-B', 'from': 'B'}),
        }


@pytest.mark.parametrize('effect', ['drop', 'hard'])
def test_drop_and_directional_hard_drain_keep_capacity(effect):
    doc = model_document(
        ('A-B',),
        time='ms',
        horizon=150,
        fib=50,
        demands={
            'd': {'source': 'A', 'destination': 'B', 'rate': 5},
            'back': {'source': 'B', 'destination': 'A', 'rate': 3},
        },
    )
    if effect == 'drop':
        with_fault(doc, 'A-B', 'drop')
    else:
        doc['domains']['net']['drain'] = {'hard': 'exclude'}
        doc['maintenance'] = {
            'work': {
                'select': {'links': 'A-B', 'from': 'A'},
                'phases': [{'drain': 'hard'}],
                'duration': 60,
            }
        }
        doc['questions']['time']['maintenance'] = ['work']
    (study,) = attached(doc).studies
    expected = (
        {
            ('A-B', 'A', 'B'): ((0, 150, 0, 11),),
            ('A-B', 'B', 'A'): ((0, 150, 0, 11),),
        }
        if effect == 'drop'
        else {
            ('A-B', 'A', 'B'): ((0, 110, 0, 11), (110, 150, 5, 11)),
            ('A-B', 'B', 'A'): ((0, 150, 3, 11),),
        }
    )
    assert rows(study) == expected


def test_a_zero_side_with_reversed_declared_endpoints():
    doc = model_document(
        ('A-B',),
        time='ms',
        horizon=100,
        fib=50,
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': 5}},
    )
    doc['network']['links']['A-B'].update(ends=['B', 'A'], capacity={'A': 6, 'B': 0})
    (study,) = attached(doc).studies
    assert rows(study) == {
        ('A-B', 'A', 'B'): ((0, 100, 5, 6),),
        ('A-B', 'B', 'A'): ((0, 100, 0, 0),),
    }


def test_loop_is_reported_with_delivery_off_and_with_unrelated_selection():
    doc = model_document(
        time='ms',
        horizon=300,
        fib=200,
        demands={'d': {'source': 'B', 'destination': 'D', 'rate': 10}},
    )
    doc['network']['nodes']['B']['fib_update_time'] = 50
    with_fault(doc, 'B-D')
    (study,) = attached(doc, selection=('A-B',)).studies
    assert rows(study) == {
        ('A-B', 'A', 'B'): ((0, 50, 0, 11), (50, 200, 5, 11), (200, 300, 0, 11)),
        ('A-B', 'B', 'A'): ((0, 50, 0, 11), (50, 300, 10, 11)),
    }
    control, cut = study.runs
    assert control.loads[0].loop_intervals == ()
    assert cut.delivery is None
    assert cut.loads[0].loop_intervals == ((50, 200),)
    (unrelated,) = attached(doc, selection=('C-D',)).studies
    assert unrelated.runs[-1].loads[0].loop_intervals == ((50, 200),)


@pytest.mark.parametrize(
    'options,status',
    [
        ({'event_budget': 0}, 'budget_exceeded'),
        ({'baseline_iterations': 1}, 'incomplete_baseline'),
    ],
)
def test_empty_coverage_keeps_empty_rows(options, status):
    doc = with_fault(model_document(time='ms', horizon=100, fib=50), 'B-D')
    (study,) = attached(doc, selection=('A-C',), **options).studies
    cut = study.runs[-1]
    assert cut.run['status'] == status and cut.covered == (0, 0)
    assert rows(study) == {('A-C', 'A', 'C'): (), ('A-C', 'C', 'A'): ()}
    assert cut.loads[0].loop_intervals == ()


def test_partial_coverage_finishes_before_the_unprocessed_event():
    doc = with_fault(model_document(time='ms', horizon=100, fib=50), 'B-D')
    del doc['questions']['time']['failures']
    doc['questions']['time']['outages'] = [{'failures': 'cut', 'start': 20}]
    (study,) = attached(doc, selection=('B-D',), event_budget=0).studies
    (row,) = study.runs
    assert row.run['status'] == 'budget_exceeded' and row.covered == (0, 20)
    assert rows(study) == {
        ('B-D', 'B', 'D'): ((0, 20, 5, 11),),
        ('B-D', 'D', 'B'): ((0, 20, 0, 11),),
    }


def test_true_on_a_network_without_wires():
    doc = model_document(
        (),
        time='ms',
        horizon=100,
        fib=50,
        demands={'d': {'source': 'A', 'destination': 'A', 'rate': 1}},
    )
    doc['network']['nodes']['A'] = {'detection_time': 0, 'fib_update_time': 50}
    answer = attached(doc)
    (study,) = answer.studies
    assert study.scopes == (n.LoadRoster(('domain', 'net'), ()),)
    assert rows(study) == {}
    assert study.runs[0].covered == (0, 100)


@pytest.mark.parametrize('selection', [(), ('unknown',), ('A-B', 'A-B'), ['A-B']])
def test_bad_selections_are_refused_before_any_run(selection, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail('Sim ran before validating the selection')

    monkeypatch.setattr(frontend, '_run_one', unexpected)
    with pytest.raises(n.Refused):
        attached(model_document(time='ms', horizon=100, fib=50), selection=selection)


def test_false_does_not_create_a_collector(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail('Sim allocated a collector with loads disabled')

    monkeypatch.setattr(frontend, 'LoadCollector', unexpected)
    answer = attached(model_document(time='ms', horizon=100, fib=50), selection=False)
    (study,) = answer.studies
    assert study.scopes is None and answer.load_size_limit is None
    assert all(row.loads is None for row in study.runs)


@pytest.mark.parametrize(
    'limit,where',
    [(351, 'rosters'), (987, 'wrapper'), (1012, 'last_interval'), (1027, None)],
)
def test_question_budget_keeps_other_outputs_and_other_questions(
    limit, where, monkeypatch
):
    doc = model_document(time='ms', horizon=100, fib=50)
    doc['failures'] = {'left': {'links': 'B-D'}, 'right': {'links': 'C-D'}}
    doc['questions']['other'] = dict(doc['questions']['time'])
    doc['questions']['time']['failures'] = ['left', 'right']
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    options = {'delivery': True, 'tables_at': (0, 60)}
    original = run(request, outputs=Outputs(**options))

    # Two 176-byte rosters. Before the last wrapper the total is 852,
    # before its second interval 1012, and at the end 1027.
    monkeypatch.setattr(frontend, '_LOAD_SIZE_LIMIT', limit)
    outputs = Outputs(loads=('A-C',), **options)
    result = run(request, outputs=outputs)
    batch = frontend.TimeRuns(request, outputs=outputs)
    ranged = batch.assemble(
        (batch.run_range(3, 4), batch.run_range(1, 3), batch.run_range(0, 1))
    )
    assert ranged.studies == result.studies
    assert ranged.native == result.native
    assert ranged.load_size_limit == result.load_size_limit
    answer = n.attach(model, request, result)
    assert result.native == original.native == answer.native
    for baseline, candidate in zip(original.studies, result.studies, strict=True):
        assert baseline.records == candidate.records
        assert [row.record() for row in baseline.runs] == [
            row.record() for row in candidate.runs
        ]

    left, right = answer.studies
    assert right.runs[-1].context['study'] == 'right'
    assert 'control' not in right.runs[-1].context
    if where is None:
        assert result.load_size_limit is answer.load_size_limit is None
        assert left.scopes == right.scopes
        assert rows(left)['A-C', 'A', 'C'] == ((0, 50, 5, 11), (50, 100, 10, 11))
        assert rows(right)['A-C', 'A', 'C'] == ((0, 50, 5, 11), (50, 100, 0, 11))
    else:
        last = result.studies[-1].runs[-1].context
        context = (
            {'model': last['model'], 'question': 'time'} if where == 'rosters' else last
        )
        for diagnostic in (answer.load_size_limit, result.load_size_limit):
            assert diagnostic is not None
            assert (
                diagnostic.reason,
                diagnostic.name,
                diagnostic.value,
                diagnostic.unit,
            ) == ('size_limit', 'load_size', limit, 'bytes')
            assert diagnostic.context == context and diagnostic.advice
        for study in (*answer.studies, *result.studies):
            assert study.scopes is None and study.load_basis is None
            assert all(row.loads is None for row in study.runs)

    other_request = n.ask(model, 'other')
    other_result = run(other_request, outputs=Outputs(loads=('A-C',)))
    other = n.attach(model, other_request, other_result)
    assert other.load_size_limit is None
    (other_study,) = other.studies
    assert rows(other_study)['A-C', 'A', 'C'] == ((0, 100, 5, 11),)
