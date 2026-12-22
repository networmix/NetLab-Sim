"""Whole demand quanta across stale weighted forwarding legs."""

import pytest

from netlab_sim.frontend import Outputs
from tests.adapters.test_model_frontend import model_document, n, time_runs


def weighted_cut(rate):
    links = ('A-B-x', 'A-B-y', 'A-B-z')
    doc = model_document(
        links,
        capacity=40,
        horizon=9,
        fib=4,
        detection=1,
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': rate}},
    )
    doc['domains']['net']['forwarding'].update(
        allocation='weighted',
        edge_weights='weights',
        weights={
            'weights': {
                'entries': [
                    {'router': node, 'link': link, 'value': weight}
                    for node in ('A', 'B')
                    for link, weight in zip(links, (1, 1, 4), strict=True)
                ]
            }
        },
    )
    doc['failures'] = {link: {'links': link, 'effect': 'down'} for link in links[:2]}
    doc['questions']['time']['outages'] = [
        {'failures': link, 'start': 0} for link in links[:2]
    ]
    return doc


@pytest.mark.parametrize(
    ('rate', 'delivered', 'volume', 'downtime'),
    [(3, 3, 0, 0), (6, 4, 10, 5), (9, 7, 10, 5)],
)
def test_detection_preserves_whole_quanta_on_stale_weighted_routes(
    rate, delivered, volume, downtime
):
    # Highest averages award the first three quanta to z (4, 2, 4/3),
    # then x, y, z (all 1), then the next three to z (4/5, 4/6, 4/7).
    # Both failed legs stay installed for 5 seconds, across detection at 1.
    # The loss rate is therefore 0, 2 or 2 until 5, and zero after install.
    request = n.ask(n.build_model(weighted_cut(rate)), 'time')
    cut = time_runs(request, outputs=Outputs(delivery=True))[-1]
    assert cut.loss[0]['volume'] == volume
    assert tuple(row['duration'] for row in cut.downtime) == (downtime,)
    for row in cut.delivery:
        start, end = row['interval']
        if start < 5:
            assert row['delivered'] == delivered
        if end > 5:
            assert row['delivered'] == rate


def test_unused_failed_weighted_legs_do_not_require_local_repair():
    doc = weighted_cut(3)
    del doc['network']['nodes']['A']['local_repair']
    request = n.ask(n.build_model(doc), 'time')
    assert time_runs(request)[-1].loss[0]['volume'] == 0
