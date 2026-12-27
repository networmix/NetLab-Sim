"""Recovery records use the event that caused each router's work."""

import netlab_model as n

from netlab_sim.frontend import Outputs, run
from tests.adapters.test_model_frontend import model_document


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
    from dataclasses import replace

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
