"""Recovery records use the event that caused each router's work."""

from dataclasses import replace
from fractions import Fraction

import netlab_model as n
import pytest

from netlab_sim.frontend import Outputs, run
from tests.adapters.test_model_frontend import model_document


@pytest.mark.parametrize(
    ('effect', 'starts_with'),
    [({'effect': 'down'}, 'detection'), ({'drain': 'hard'}, 'spf')],
)
def test_recovery_names_work_and_the_return_to_service(effect, starts_with):
    doc = model_document(
        ('A-B', 'B-C'),
        detection=2,
        fib=3,
        horizon=45,
        demands={'a': {'source': 'A', 'destination': 'C', 'rate': 4}},
    )
    doc['domains']['net'].update(spf_delay=1, drain={'hard': 'exclude'})
    doc['maintenance'] = {
        'upgrade': {
            'select': {'nodes': 'B'},
            'duration': 15,
            'phases': [effect],
            'windows': [{'start': 5, 'end': 30}],
        }
    }
    doc['questions']['time']['maintenance'] = ['upgrade']
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    answer = n.attach(
        model, request, run(request, outputs=Outputs(recovery=True, delivery=True))
    )
    (timed,) = answer.studies[0].runs
    steps = timed.recovery['steps']
    for kind, at in [('task_start', 5), ('task_end', 20)]:
        (event,) = [i for i, row in enumerate(timed.events) if row['kind'] == kind]
        step_kind = starts_with if kind == 'task_start' else 'spf'
        assert any(
            s.get('event') == event and s['kind'] == step_kind and s['start'] == at
            for s in steps
        )
    document = n.project_answers(model, (answer,), versions={'netlab-sim': 'test'})
    assert n.build_answers(document, model=model) == document


def test_recovery_names_the_health_phase_that_drains_a_bundle():
    from tests.adapters.test_health_questions import network

    doc = network()
    doc['domains']['net']['spf_delay'] = 1
    doc['rules'][0]['set']['fib_update_time'] = 1
    model = n.build_model(doc)
    request = n.ask(model, 'q')
    result = run(request, outputs=Outputs(recovery=True, delivery=True))
    answer = n.attach(model, request, result)
    (timed,) = answer.studies[0].runs
    (event,) = [
        i for i, row in enumerate(timed.events) if row['kind'] == 'health_phase'
    ]
    assert any(
        s.get('event') == event and s['kind'] == 'spf' and s['start'] == 6
        for s in timed.recovery['steps']
    )
    document = n.project_answers(model, (answer,), versions={'netlab-sim': 'test'})
    assert n.build_answers(document, model=model) == document

    # A prior health observation cannot stand in for the drain it led to.
    observed = next(
        i for i, row in enumerate(timed.events) if row['kind'] == 'health_broken'
    )
    recovery = timed.recovery
    steps = tuple(
        {**step, 'event': observed} if step.get('event') == event else step
        for step in recovery['steps']
    )
    study = result.studies[0]
    corrupted = replace(study.runs[0], recovery={**recovery, 'steps': steps})
    with pytest.raises(n.Refused, match='named recovery event must change the network'):
        n.attach(
            model,
            request,
            replace(result, studies=(replace(study, runs=(corrupted,)),)),
        )


def test_independent_tasks_keep_their_own_events_in_one_batch():
    doc = model_document(
        ('A-B', 'B-C', 'X-Y', 'Y-Z'),
        detection=2,
        fib=3,
        horizon=40,
        demands={
            'a': {'source': 'A', 'destination': 'C', 'rate': 4},
            'x': {'source': 'X', 'destination': 'Z', 'rate': 4},
        },
    )
    doc['domains']['net']['spf_delay'] = 1
    doc['maintenance'] = {
        'upgrade': {
            'select': {'nodes': ['B', 'Y']},
            'duration': 15,
            'phases': [{'effect': 'down'}],
            'windows': [{'start': 5, 'end': 30}],
        }
    }
    doc['questions']['time']['maintenance'] = ['upgrade']
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    answer = n.attach(model, request, run(request, outputs=Outputs(recovery=True)))
    (timed,) = answer.studies[0].runs
    starts = [event for event in timed.events if event['kind'] == 'task_start']
    assert len(starts) == 2 and starts[1]['batch'] == starts[0]['position']
    for node, peer in [('A', 'B'), ('X', 'Y')]:
        for kind in ('task_start', 'task_end'):
            (event,) = [
                i
                for i, row in enumerate(timed.events)
                if row['kind'] == kind and row['element']['task'][-1] == peer
            ]
            assert any(
                s.get('event') == event and s['node'] == node
                for s in timed.recovery['steps']
            )


@pytest.mark.parametrize(('failed', 'repaired'), [(15, None), (0, 3)])
def test_detection_keeps_the_first_loss_of_carrier(failed, repaired):
    doc = model_document(
        ('A-B', 'B-C', 'A-C'),
        detection=20,
        fib=3,
        horizon=60,
        demands={'a': {'source': 'A', 'destination': 'C', 'rate': 4}},
    )
    doc['domains']['net']['spf_delay'] = 1
    doc['failures'] = {'wire': {'links': 'A-C'}, 'router': {'nodes': 'C'}}
    outage = {'failures': 'router', 'start': failed}
    if repaired is not None:
        outage['end'] = repaired
    doc['questions']['time']['outages'] = [{'failures': 'wire', 'start': 0}, outage]
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    result = run(request, outputs=Outputs(recovery=True))
    timed = result.studies[0].runs[0]
    (step,) = [
        step
        for step in timed.recovery['steps']
        if (step['kind'], step['node'], step.get('link')) == ('detection', 'A', 'A-C')
    ]
    assert (step['start'], step['end']) == (0, 20)
    event = timed.events[step['event']]
    assert event['kind'] == 'outage_start'
    assert event['element']['link'] == 'A-C'
    n.attach(model, request, result)


def test_recovery_records_the_destination_receiving_route_after_restart():
    doc = model_document(
        ('A-B',),
        detection=2,
        fib=0,
        horizon=60,
        demands={'a': {'source': 'A', 'destination': 'B', 'rate': 4}},
    )
    doc['domains']['net']['spf_delay'] = 30
    doc['failures'] = {'router': {'nodes': 'B'}}
    doc['questions']['time']['outages'] = [{'failures': 'router', 'start': 0, 'end': 5}]
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    result = run(request, outputs=Outputs(recovery=True, delivery=True))
    timed = result.studies[0].runs[0]
    recovery = timed.recovery
    assert recovery is not None
    initial = next(row for row in recovery['initial'] if row['node'] == 'B')
    assert {'destination': 'B', 'protocol': 'local', 'next_hops': ()} in initial[
        'routes'
    ]
    routes = [
        (
            change['instant'],
            route.get('protocol'),
            timed.events[change['event']]['kind'],
        )
        for change in recovery['changes']
        if change['node'] == 'B'
        for route in change['routes']
        if route['destination'] == 'B'
    ]
    assert routes == [(2, None, 'outage_start'), (35, 'local', 'outage_end')]
    n.attach(model, request, result)


def test_recovery_preserves_a_weight_of_zero():
    from tests.adapters.test_weight_table_gaps import weighted

    model = n.build_model(weighted({('A', 'A-B'): 1, ('A', 'A-C'): 0}))
    request = n.ask(model, 'time')
    result = run(request, outputs=Outputs(recovery=True))
    recovery = result.studies[0].runs[0].recovery
    assert recovery is not None
    initial = next(row for row in recovery['initial'] if row['node'] == 'A')
    route = next(route for route in initial['routes'] if route['destination'] == 'D')
    assert {hop['link']: hop['weight'] for hop in route['next_hops']} == {
        'A-B': 1,
        'A-C': 0,
    }
    n.attach(model, request, result)


def test_independent_simultaneous_failures_keep_their_own_event():
    doc = model_document(
        ('A-B', 'B-C', 'X-Y', 'Y-Z'),
        detection=2,
        fib=3,
        horizon=20,
        demands={
            'a': {'source': 'A', 'destination': 'C', 'rate': 4},
            'x': {'source': 'X', 'destination': 'Z', 'rate': 4},
        },
    )
    doc['domains']['net']['spf_delay'] = 1
    cuts = ('B-C', 'Y-Z')
    doc['failures'] = {link: {'links': link, 'effect': 'down'} for link in cuts}
    doc['questions']['time']['outages'] = [
        {'failures': link, 'start': 0} for link in cuts
    ]
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (timed,) = (
        n.attach(model, request, run(request, outputs=Outputs(recovery=True)))
        .studies[0]
        .runs
    )
    recovery = timed.recovery
    assert recovery is not None
    for node, link in [('A', 'B-C'), ('X', 'Y-Z')]:
        (change,) = [row for row in recovery['changes'] if row['node'] == node]
        assert change['instant'] == 6
        step = recovery['steps'][change['step']]
        chain = []
        while True:
            chain.append(step['kind'])
            event = timed.events[step['event']]
            assert event['element']['link'] == link
            if 'after' not in step:
                break
            step = recovery['steps'][step['after']]
        assert chain == ['fib_update', 'spf', 'detection']


def test_open_r_recovery_is_optional_and_follows_the_link_failure():
    from tests.adapters.test_open_r_questions import TRIANGLE, standalone

    model = n.build_model(standalone(TRIANGLE, {'S-D': 0}))
    request = n.ask(model, 'time')
    result = run(request, outputs=Outputs(recovery=True))
    on = n.attach(model, request, result).studies[0].runs[-1]
    off = n.attach(model, request, run(request)).studies[0].runs[-1]
    assert off.recovery is None and replace(on, recovery=None) == off
    recovery = on.recovery
    assert recovery is not None
    (change,) = [row for row in recovery['changes'] if row['node'] == 'S']
    assert change['instant'] == 93
    steps = []
    position = change['step']
    while position is not None:
        step = recovery['steps'][position]
        assert on.events[step['event']]['element']['link'] == 'S-D'
        steps.append(step['kind'])
        position = step.get('after')
    assert steps == [
        'fib_update',
        'spf',
        'flooding',
        'flooding',
        'link_down',
        'detection',
    ]


def test_recovery_rejects_mutated_fields_of_a_simulated_record():
    from tests.adapters.test_open_r_questions import TRIANGLE, standalone

    model = n.build_model(standalone(TRIANGLE, {'S-D': 0}))
    request = n.ask(model, 'time')
    result = run(request, outputs=Outputs(recovery=True))
    study = result.studies[0]
    row = study.runs[-1]
    recovery = row.recovery
    assert recovery is not None
    answer = n.attach(model, request, result)
    original = answer.studies[0].runs[-1]
    document = n.project_answers(model, (answer,), versions={'netlab-sim': 'test'})
    assert n.build_answers(document, model=model) == document
    run_path = ('answers', 0, 'result', 'studies', 0, 'runs', len(study.runs) - 1)

    def assign(value, path, replacement):
        if not path:
            return replacement
        key, *rest = path
        if isinstance(key, int):
            return tuple(
                assign(item, rest, replacement) if key == index else item
                for index, item in enumerate(value)
            )
        return {**value, key: assign(value.get(key), rest, replacement)}

    def attach(path, value):
        name, *inner = path
        changed = replace(row, **{name: assign(getattr(row, name), inner, value)})
        return (
            n.attach(
                model,
                request,
                replace(
                    result, studies=(replace(study, runs=(*study.runs[:-1], changed)),)
                ),
            )
            .studies[0]
            .runs[-1]
        )

    steps = recovery['steps']
    change_at = next(
        i for i, change in enumerate(recovery['changes']) if change['node'] == 'S'
    )
    change = recovery['changes'][change_at]
    indices = {'fib_update': change['step']}
    step = steps[change['step']]
    while 'after' in step:
        index = step['after']
        step = steps[index]
        indices[step['kind']] = index

    for kind in ('detection', 'flooding', 'spf', 'fib_update'):
        index = indices[kind]
        step = steps[index]
        changes = {
            'kind': 'flooding' if kind != 'flooding' else 'detection',
            'node': 'outside' if kind != 'detection' else 'A',
            'start': step['end'] + 1,
            'end': request.time.horizon,
            'event': len(row.events),
            'cause': 'unknown',
            'after': len(steps),
            'joined': (index,),
        }
        if kind == 'detection':
            changes['link'] = 'S-A'
        else:
            changes['link'] = 'S-D'
        changes['to'] = step['node']
        assert set(step) <= changes.keys()
        for key, value in changes.items():
            path = ('recovery', 'steps', index, key)
            with pytest.raises(n.Refused, match='steps') as refused:
                attach(path, value)
            assert refused.value.refusals[0].places
            with pytest.raises((n.Refused, ValueError), match='steps'):
                n.build_answers(
                    assign(document, (*run_path, *path), value), model=model
                )

    for path, replacement in (
        (('events', 0, 'element', 'link'), 'S-A'),
        (('events', 0, 'kind'), 'outage_end'),
        (('events', 0, 'instant'), 1),
        (('events', 0, 'position'), -1),
        (('events', 0, 'cause', 'cause', 'effect'), 'drop'),
        (('events', 0, 'cause', 'interval', 0), 1),
        (('events', 0, 'batch'), 999),
        (('events', 0, 'reason'), {'invalid': True}),
        (('recovery', 'changes', change_at, 'instant'), change['instant'] + 1),
        (('recovery', 'changes', change_at, 'node'), 'outside'),
        (('recovery', 'changes', change_at, 'step'), indices['spf']),
        (('recovery', 'changes', change_at, 'event'), len(row.events)),
        (('recovery', 'changes', change_at, 'cause'), 'unknown'),
    ):
        with pytest.raises((n.Refused, ValueError)):
            attach(path, replacement)
        with pytest.raises((n.Refused, ValueError)):
            n.build_answers(
                assign(document, (*run_path, *path), replacement), model=model
            )
    for index in indices.values():
        for key in ('start', 'end'):
            instant = steps[index][key]
            assert (
                attach(('recovery', 'steps', index, key), Fraction(instant)) == original
            )


def test_detection_of_an_expanded_wire_names_its_own_peer():
    doc = model_document(
        ('A-B', 'A-C', 'C-B'),
        detection=2,
        fib=3,
        horizon=20,
        demands={'b': {'source': 'A', 'destination': 'B', 'rate': 4}},
    )
    doc['network']['links'] = {
        'fan': {'ends': ['A', ['B', 'C']], 'capacity': 11},
        'C-B': {'ends': ['C', 'B'], 'capacity': 11},
    }
    doc['domains']['net']['spf_delay'] = 1
    doc['failures'] = {'cut': {'nodes': 'B', 'effect': 'down'}}
    doc['questions']['time']['outages'] = [{'failures': 'cut', 'start': 0}]
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    result = run(request, outputs=Outputs(recovery=True))
    (study,) = result.studies
    (row,) = study.runs
    recovery = row.recovery
    assert recovery is not None
    n.attach(model, request, result)
    steps = recovery['steps']
    index = next(
        i
        for i, step in enumerate(steps)
        if step['kind'] == 'detection' and step['node'] == 'A'
    )
    assert steps[index]['link'] == 'fan'
    assert steps[index]['to'] == 'B'
    for changes in ({'to': 'C'}, {'node': 'C'}, {'to': None}):
        step = {
            key: value
            for key, value in {**steps[index], **changes}.items()
            if value is not None
        }
        changed = replace(
            row,
            recovery={
                **recovery,
                'steps': (*steps[:index], step, *steps[index + 1 :]),
            },
        )
        with pytest.raises(n.Refused, match='Detection'):
            n.attach(
                model,
                request,
                replace(result, studies=(replace(study, runs=(changed,)),)),
            )


def test_detection_names_the_start_after_a_simultaneous_end():
    doc = model_document(
        ('A-X', 'X-T', 'A-Y', 'Y-T', 'X-Y'),
        detection=2,
        fib=1,
        horizon=60,
        demands={
            'a': {'source': 'A', 'destination': 'T', 'rate': 4},
            'y': {'source': 'X', 'destination': 'Y', 'rate': 3},
        },
    )
    doc['domains']['net'].update(spf_delay=1, drain={'soft': {'metric': 100}})
    doc['maintenance'] = {
        'upgrade': {
            'select': {'nodes': ['X', 'Y']},
            'duration': 15,
            'phases': [{'effect': 'down'}, {'after': 10, 'drain': 'soft'}],
            'max_parallel': 1,
            'order': ['name'],
            'windows': [{'start': 10, 'end': 50}],
        }
    }
    doc['questions']['time']['maintenance'] = ['upgrade']
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    result = run(request, outputs=Outputs(recovery=True, delivery=True))
    answer = n.attach(model, request, result)
    (timed,) = answer.studies[0].runs
    (start,) = [
        i
        for i, row in enumerate(timed.events)
        if row['kind'] == 'task_start' and row['instant'] == 25
    ]
    assert any(
        step.get('event') == start and step['kind'] == 'detection'
        for step in timed.recovery['steps']
    )
    assert any(
        step['kind'] == 'spf' and step['start'] == 25 and step.get('cause') == 'unknown'
        for step in timed.recovery['steps']
    )


def test_a_simultaneous_drop_does_not_arm_detection():
    doc = model_document(
        ('A-B', 'B-C', 'C-A'),
        detection=2,
        fib=1,
        horizon=40,
        demands={'a': {'source': 'A', 'destination': 'B', 'rate': 4}},
    )
    doc['domains']['net']['spf_delay'] = 1
    doc['maintenance'] = {
        'upgrade': {
            'select': {'links': 'A-B'},
            'duration': 15,
            'phases': [{'effect': 'down'}],
            'windows': [{'start': 5, 'end': 20}],
        }
    }
    doc['failures'] = {'discard': {'nodes': 'A', 'effect': 'drop'}}
    doc['questions']['time'].update(
        maintenance=['upgrade'],
        outages=[{'failures': 'discard', 'start': 5, 'end': 10}],
    )
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    result = run(request, outputs=Outputs(recovery=True, delivery=True))
    (timed,) = n.attach(model, request, result).studies[0].runs
    (start,) = [i for i, row in enumerate(timed.events) if row['kind'] == 'task_start']
    assert any(
        step.get('event') == start
        and step['kind'] == 'detection'
        and step['link'] == 'A-B'
        for step in timed.recovery['steps']
    )


@pytest.mark.parametrize('other', ['none', 'overlap', 'touching', 'repair'])
def test_work_origin_ignores_outages_without_a_transition(other):
    from tests.adapters.test_tunnel_questions import ask, network, outages

    doc = network(
        {'E Em': 40, 'Em E2': 40, 'E En': 40, 'En E2': 40},
        {'e': ('E', 'E2', 10)},
        metrics={'E En': 3, 'En E2': 3},
        fib=3,
        horizon=200,
        controller_phase=20,
    )
    doc['domains']['wan'].update(spf_delay=1)
    doc['domains']['wan']['forwarding']['routing'] = 'open_r'
    for node in doc['network']['nodes'].values():
        node.update(detection_time=1, local_repair=False)
    if other in ('overlap', 'touching'):
        outages(doc, ('Em-E2', 3, 20), ('Em-E2', 3 if other == 'overlap' else 20, 140))
    else:
        outages(doc, ('Em-E2', 3, 140))
    if other == 'repair':
        doc['failures']['spare'] = {'links': 'En-E2', 'effect': 'down'}
        doc['questions']['loss']['outages'].append(
            {'failures': 'spare', 'start': 8, 'end': 20}
        )
    doc['maintenance'] = {
        'job': {
            'select': {'nodes': 'Em'},
            'duration': 120,
            'phases': [{'effect': 'down'}],
            'windows': [{'start': 20, 'end': 190}],
        },
    }
    doc['questions']['loss']['maintenance'] = ['job']
    timed, _ = ask(
        doc,
        {('gold', 'E', 'E2'): ('E Em E2', 'E En E2')},
        {'gold': 1},
        outputs=Outputs(recovery=True, delivery=True),
    )
    if other != 'repair':
        assert timed.loss[0]['volume'] == 220
    (change,) = (
        row
        for row in timed.recovery['changes']
        if row['node'] == 'Em' and row['instant'] == 21
    )
    if other == 'repair':
        assert change['cause'] == 'unknown'
    else:
        (work,) = (
            index
            for index, event in enumerate(timed.events)
            if event['kind'] == 'task_start'
        )
        assert change['event'] == work
        assert timed.recovery['steps'][change['step']]['event'] == work


def test_recovery_rejects_empty_work_as_cause_even_when_its_batch_changed():
    doc = model_document(
        ('A-B', 'B-C', 'C-A'),
        detection=2,
        fib=1,
        horizon=40,
        demands={'a': {'source': 'A', 'destination': 'B', 'rate': 4}},
    )
    doc['domains']['net']['spf_delay'] = 1
    doc['maintenance'] = {
        name: {
            'select': {'nodes': node},
            'duration': 15,
            'phases': phases,
            'windows': [{'start': 5, 'end': 20}],
        }
        for name, node, phases in [
            ('check', 'A', []),
            ('upgrade', 'B', [{'effect': 'down'}]),
        ]
    }
    doc['questions']['time']['maintenance'] = ['check', 'upgrade']
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    result = run(request, outputs=Outputs(recovery=True, delivery=True))
    (study,) = result.studies
    (timed,) = study.runs
    recovery = timed.recovery
    assert recovery is not None
    n.attach(model, request, result)
    quiet, down = [
        i for i, row in enumerate(timed.events) if row['kind'] == 'task_start'
    ]
    assert timed.events[down]['batch'] == timed.events[quiet]['position']
    assert timed.events[quiet]['work_effect'] == 'none'
    steps = tuple(
        {**step, 'event': quiet}
        if step.get('event') == down and step['kind'] == 'spf'
        else step
        for step in recovery['steps']
    )
    assert steps != recovery['steps']
    corrupted = replace(timed, recovery={**recovery, 'steps': steps})
    bad = replace(result, studies=(replace(study, runs=(corrupted,)),))
    with pytest.raises(n.Refused, match='named recovery event must change the network'):
        n.attach(model, request, bad)


def parallel_carriers(*outages, routing):
    doc = model_document(
        ('A-B', 'B-C', 'A-C'),
        detection=2,
        fib=3,
        horizon=65,
        demands={'a': {'source': 'A', 'destination': 'C', 'rate': 4}},
    )
    doc['domains']['net']['spf_delay'] = 1
    doc['domains']['net']['forwarding']['routing'] = routing
    for link in doc['network']['links'].values():
        link['delay'] = 1
    doc['physical'] = {
        'here': {},
        'there': {},
        'p': {'ends': ['here', 'there']},
        'q': {'ends': ['here', 'there']},
    }
    doc['network']['nodes']['A']['location'] = 'here'
    doc['network']['nodes']['C']['location'] = 'there'
    doc['network']['links']['A-C']['via'] = {'p': 1, 'q': 1}
    doc['failures'] = {
        f'cut{i}': {'physical': carrier, 'effect': 'down'}
        for i, (carrier, _, _) in enumerate(outages)
    }
    doc['questions']['time']['outages'] = [
        {'failures': f'cut{i}', 'start': start, 'end': end}
        for i, (_, start, end) in enumerate(outages)
    ]
    return doc


@pytest.mark.parametrize('routing', ['shortest_paths', 'open_r'])
def test_a_sampled_drop_cannot_cause_loss_of_carrier(routing):
    doc = parallel_carriers(('p', 0, 40), ('q', 0, 30), routing=routing)
    doc['failures']['initial'] = {'links': 'A-C', 'effect': 'drop'}
    doc['questions']['time']['failures'] = ['initial']
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    result = run(request, outputs=Outputs(recovery=True))
    n.attach(model, request, result)
    timed = result.studies[0].runs[-1]
    assert timed.events[0]['kind'] == 'failed'
    steps = [step for step in timed.recovery['steps'] if step['start'] < 30]
    assert any(step['kind'] == 'detection' for step in steps)
    assert all(step.get('event') != 0 for step in steps)
    assert all(
        step['cause'] == 'unknown' for step in steps if step['kind'] == 'detection'
    )


@pytest.mark.parametrize('routing', ['shortest_paths', 'open_r'])
@pytest.mark.parametrize('repeat', [(10, 30), (10, 27), (7, 30)])
def test_overlapping_outage_on_one_carrier_leaves_the_other_as_cause(routing, repeat):
    doc = parallel_carriers(
        ('p', 5, 40), ('q', 10, 30), ('p', *repeat), routing=routing
    )
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    result = run(request, outputs=Outputs(recovery=True))
    n.attach(model, request, result)
    timed = result.studies[0].runs[0]
    periods = [(10, 30)]
    if routing == 'shortest_paths':
        periods.append((30, 40))
    for start, end in periods:
        (index,) = [
            i
            for i, row in enumerate(timed.events)
            if row['instant'] == start and row['element'] == {'physical': 'q'}
        ]
        steps = [
            step
            for step in timed.recovery['steps']
            if start <= step['start'] < end
            and step['kind'] in {'detection', 'link_down', 'spf', 'fib_update'}
        ]
        assert steps
        assert {step.get('event') for step in steps} == {index}
