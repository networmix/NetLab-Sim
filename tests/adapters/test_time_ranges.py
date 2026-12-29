"""Time question ranges keep the original run indices and ordered outcome."""

import pickle

import pytest

from netlab_sim import frontend
from netlab_sim.frontend import Outputs, RunRefused, TimeRuns, run
from tests.adapters.test_bgp_questions import EXITS
from tests.adapters.test_bgp_questions import document as bgp_document
from tests.adapters.test_campaign_questions import rollout
from tests.adapters.test_health_questions import network as health_document
from tests.adapters.test_model_frontend import maintenance_document, model_document, n
from tests.adapters.test_tunnel_questions import PATHS, Controller, cut


def paired_failures(doc):
    doc.setdefault('failures', {}).update(
        {'left': {'links': 'B-D'}, 'right': {'links': 'C-D'}}
    )
    doc['questions']['time']['failures'] = ['left', 'right']
    return doc


@pytest.mark.parametrize(
    'kind',
    [
        'tunnels',
        'bgp',
        'health',
        'maintenance',
        'campaign',
        'random',
        'profile',
        'combine',
    ],
)
def test_time_range_round_trip(kind):
    question, callbacks = 'time', {}
    if kind == 'tunnels':
        doc, question = cut('E1-X'), 'loss'
        callbacks = {'repeatable_controller': True}
    elif kind == 'bgp':
        doc = bgp_document(EXITS)
        doc['questions'][question]['failures'] = ['E1-X']
    elif kind in ('health', 'campaign'):
        doc, question = (health_document() if kind == 'health' else rollout()), 'q'
        doc['failures']['initial'] = {'links': 'spare'}
        doc['questions'][question]['failures'] = 'initial'
    elif kind == 'maintenance':
        doc = paired_failures(maintenance_document())
        callbacks = {'gate': lambda _: ()}
    elif kind == 'random':
        doc = model_document(
            ('A-B',),
            horizon=16,
            fib=0,
            demands={
                'd': {'source': 'A', 'destination': 'B', 'rate': 5},
            },
        )
        doc['network']['links']['A-B'].update(
            time_to_failure={'mean': 5, 'distribution': 'constant'},
            time_to_repair={'mean': 2, 'distribution': 'constant'},
        )
        doc['questions'][question].update(
            random_failures={'links': 'A-B'}, seed=91, iterations=2
        )
    else:
        doc = paired_failures(model_document(time='ms', horizon=100, fib=50))
        demand = doc['demands']['d']
        if kind == 'profile':
            demand['scale'] = {'values': [1, 2], 'every': 50}
        else:
            for name in ('B', 'C'):
                doc['network']['nodes'][name]['attrs'] = {'site': name}
            demand.update(
                destination={'nodes': ['B', 'C'], 'group_by': 'attrs.site'},
                mode='combine',
            )

    def prepare():
        model = n.build_model(doc)
        request = n.ask(model, question)
        options = dict(callbacks)
        if kind == 'tunnels':
            options['controller'] = Controller(model, PATHS)
        return TimeRuns(
            request,
            outputs=Outputs(
                loads=True, delivery=True, recovery=True, fullest=True, tables_at=(0,)
            ),
            **options,
        )

    batch = prepare()
    assert batch.count >= 2
    head = pickle.loads(pickle.dumps(prepare().run_range(0, 1)))
    tail = pickle.loads(pickle.dumps(prepare().run_range(1, batch.count)))
    whole = batch.assemble((batch.run_range(0, batch.count),))
    ranged = batch.assemble((tail, head))
    assert ranged.studies == whole.studies
    assert ranged.native == whole.native


def test_ranges_from_separate_requests_keep_budget_and_output():
    doc = paired_failures(model_document(time='ms', horizon=100, fib=50))
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    options = dict(outputs=Outputs(loads=True, tables_at=(0, 60)), event_budget=0)
    whole = run(request, **options)
    batch = TimeRuns(request, **options)
    worker = TimeRuns(n.ask(n.build_model(doc), 'time'), **options)
    assert batch.count == worker.count == 4
    head = batch.run_range(0, 1)
    tail = pickle.loads(pickle.dumps(worker.run_range(1, 4)))
    assert (tail.start, tail.stop, len(tail.seconds), tail.refused) == (1, 4, 3, False)
    ranged = batch.assemble((tail, head))
    assert (
        n.attach(model, request, ranged).studies
        == n.attach(model, request, whole).studies
    )
    assert ranged.native == whole.native
    assert [row.run['status'] for study in ranged.studies for row in study.runs].count(
        'budget_exceeded'
    ) == 2
    with pytest.raises(ValueError, match='cover the time question'):
        batch.assemble((tail,))
    with pytest.raises(ValueError, match='cover the time question'):
        batch.assemble((head, head, tail))
    with pytest.raises(ValueError, match='different time question or options'):
        TimeRuns(request, event_budget=1).assemble((head, tail))


def test_assembly_raises_first_refusal_even_when_later_range_finished_first(
    monkeypatch,
):
    request = n.ask(n.build_model(paired_failures(model_document())), 'time')
    original = frontend._run_one
    first = n.Refusal('missing-fact', 'refusal in first study')
    second = n.Refusal('missing-fact', 'refusal in second study')

    def fail(*args, **kwargs):
        study, index = args[-3]
        if index == 1:
            raise RunRefused(
                [first if study == 0 else second], ({'element': {'link': 'B-D'}},)
            )
        return original(*args, **kwargs)

    monkeypatch.setattr(frontend, '_run_one', fail)
    batch = TimeRuns(request)
    tail = pickle.loads(pickle.dumps(batch.run_range(2, 4)))
    head = pickle.loads(pickle.dumps(batch.run_range(0, 2)))
    assert tail.refused and head.refused
    for ranges in ((tail, head), (head,)):
        with pytest.raises(RunRefused) as exc:
            batch.assemble(ranges)
        assert exc.value.refusals == (first,)
        assert exc.value.causes == ({'element': {'link': 'B-D'}},)


def test_ranges_keep_the_callers_gate_cache():
    request = n.ask(n.build_model(paired_failures(maintenance_document())), 'time')
    asked = set()
    seen = []

    def gate(call):
        key = (call.time, call.questions)
        seen.append(key in asked)
        asked.add(key)
        return ()

    whole = run(request, gate=gate)
    asked.clear()
    seen.clear()
    batch = TimeRuns(request, gate=gate)
    head = batch.run_range(0, 1)
    seen.clear()
    ranged = batch.assemble((head, batch.run_range(1, batch.count)))
    assert any(seen)
    assert ranged.studies == whole.studies and ranged.native == whole.native
