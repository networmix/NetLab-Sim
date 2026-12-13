"""Capture replayability must not change the attached time measurements."""

import os

import pytest

if os.environ.get('NETLAB_SIM_REQUIRE_MODEL'):
    import netlab_model as n
else:
    n = pytest.importorskip('netlab_model')

from netlab_sim.frontend import Outputs, run  # noqa: E402
from tests.adapters.test_model_frontend import (  # noqa: E402
    answer_replay,
    model_document,
    requires_netgraph,
)


@pytest.mark.parametrize('capacity, expected', [(8, (3, 5)), (7, (3, 4))])
def test_capture_preserves_measured_loss(capacity, expected):
    model = n.build_model(
        model_document(
            ('A-B',),
            capacity=capacity,
            horizon=1,
            demands={
                'a': {'source': 'A', 'destination': 'B', 'rate': 3},
                'b': {'source': 'A', 'destination': 'B', 'rate': 5},
            },
        )
    )
    request = n.ask(model, 'time')
    (plain,) = n.attach(
        model, request, run(request, outputs=Outputs(delivery=True))
    ).studies
    assert tuple(row['delivered'] for row in plain.runs[0].delivery) == expected
    assert plain.value('lost', 0) == 8 - sum(expected)

    result = run(request, outputs=Outputs(delivery=True, tables_at=(0,)))
    (producer,) = result.studies
    assert 'table' in producer.runs[0].tables_at[0]
    (measured,) = n.attach(model, request, result).studies
    assert measured.runs[0].loss == plain.runs[0].loss
    assert measured.runs[0].delivery == plain.runs[0].delivery
    assert measured.value('lost', 0) == 8 - sum(expected)
    (capture,) = measured.runs[0].tables_at
    assert capture['instant'] == 0
    assert 'reason' not in capture
    record = measured.records[capture['table']]
    # A capture records the offered traffic, not what fit on the link.
    assert tuple(row['sources'][0]['units'] for row in record['offers']['rows']) == (
        3,
        5,
    )


@requires_netgraph
@pytest.mark.parametrize('rates, delivered', [((3, 5), (3, 4)), ((5, 3), (5, 2))])
def test_overloaded_capture_replays_the_measured_sharing(rates, delivered):
    demands = {
        name: {'source': 'A', 'destination': 'B', 'rate': rate}
        for name, rate in zip('ab', rates, strict=True)
    }
    model = n.build_model(
        model_document(('A-B',), capacity=7, horizon=1, demands=demands)
    )
    request = n.ask(model, 'time')
    outputs = Outputs(delivery=True, tables_at=(0,))
    (measured,) = n.attach(model, request, run(request, outputs=outputs)).studies
    assert tuple(row['delivered'] for row in measured.runs[0].delivery) == delivered
    assert measured.value('lost', 0) == 1

    record = measured.records[measured.runs[0].tables_at[0]['table']]
    results = n.build_results({'results': {'snapshot': record}})
    replay_request = n.ask(model, 'replay', results=results)
    (replayed,) = answer_replay(model, replay_request).studies
    assert tuple(replayed.value('delivered', 0)) == delivered
    assert sum(replayed.value('lost_capacity', 0)) == 1
