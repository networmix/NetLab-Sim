"""A full direction can reduce two paths before their next weighted split."""

import pytest

from tests.adapters.test_model_frontend import Outputs, model_document, n, run


@pytest.mark.parametrize('node', ['A', 'X'])
@pytest.mark.parametrize('capacity', [2, 3])
def test_overload_may_change_the_whole_unit_division(node, capacity):
    metrics = {
        'S-A': 2,
        'S-B': 3,
        'A-B': 1,
        'B-C': 2,
        'C-A': 2,
        'A-T': 7,
        'B-T': 1,
        'C-T': 2,
        'C-T-alt': 9,
    }
    doc = model_document(
        tuple(metrics),
        horizon=7,
        capacity=100,
        fib=20,
        demands={'d': {'source': 'S', 'destination': 'T', 'rate': 3}},
    )
    nodes, links = (doc['network'][key] for key in ('nodes', 'links'))
    nodes[node] = nodes.pop('A')
    nodes['C']['fib_update_time'] = 0
    nodes['B']['fib_update_time'] = 3
    for name, row in links.items():
        row.update(
            ends=[node if end == 'A' else end for end in row['ends']],
            metric=metrics[name],
            capacity=capacity if name == 'B-C' else 100,
        )
    weights = {
        'S': {'S-A': 5, 'S-B': 3},
        'C': {'C-A': 2, 'C-T-alt': 3, 'C-T': 1, 'B-C': 1},
    }
    entries = [
        {'router': router, 'link': link, 'value': weight}
        for router, group in weights.items()
        for link, weight in group.items()
    ]
    doc['domains']['net']['forwarding'].update(
        allocation='weighted', edge_weights='w', weights={'w': {'entries': entries}}
    )
    doc['failures'] = {
        link: {'links': link, 'effect': 'down'} for link in ('B-T', 'C-T')
    }
    doc['questions']['time']['outages'] = [
        {'failures': 'B-T', 'start': 0},
        {'failures': 'C-T', 'start': 5},
    ]
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    if capacity == 2:
        with pytest.raises(n.Refused, match='loop'):
            run(request, outputs=Outputs(delivery=True, loads=True))
    else:
        answer = n.attach(
            model, request, run(request, outputs=Outputs(delivery=True, loads=True))
        )
        (row,) = [
            row
            for row in answer.studies[0].runs[-1].delivery
            if row['interval'] == (5, 7)
        ]
        assert row['delivered'] == 2
        assert row['loss'] == {'loop': 1}
