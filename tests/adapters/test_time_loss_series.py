"""Loss attribution by location, verified against the unfiltered placement."""

from collections import Counter

import pytest

from netlab_sim import frontend
from tests.adapters.test_model_frontend import model_document, n
from tests.adapters.test_time_load_series import attached


def balance_errors(model, edges, report, losses, *, attempted=False):
    """Compare two sides of the balance with separate ledgers for nodes and causes."""
    available, consumed = Counter(), Counter()
    expected_causes, recorded_causes = Counter(), Counter()
    names = {
        'CONGESTION': 'capacity',
        'LINK_DOWN': 'down',
        'RX_DOWN': 'down',
        'EGRESS_DOWN': 'down',
        'ELEMENT_DROP': 'drop',
        'NO_ROUTE': 'no_route',
        'POLICY_DOWN': 'no_route',
        'SID_UNKNOWN': 'no_route',
        'HARD_DRAIN': 'hard_drain',
        'LOOP': 'loop',
    }
    for edge, (_, sender, receiver), present in edges:
        if present & (1 << (edge % 2)):
            value = int((report.offered if attempted else report.carried)[edge])
            available[receiver] += value
            consumed[sender] += value
    for flow in model.flows:
        demand = report.demands[flow.id]
        available[model.nodes[flow.source]] += int(demand.offered)
        consumed[model.nodes[flow.destination]] += int(demand.delivered)
        for reason, _, dropped in demand.drops:
            if dropped:
                expected_causes[names[reason]] += int(dropped)
    for (side, place, cause, _), units in losses.items():
        node = place if side == 'at' else place[1 if side == 'out' else 2]
        consumed[node] += units
        recorded_causes[cause] += units
    return {
        'routers': {
            node: (available[node], consumed[node])
            for node in available.keys() | consumed.keys()
            if available[node] != consumed[node]
        },
        'causes': {
            cause: (expected_causes[cause], recorded_causes[cause])
            for cause in expected_causes.keys() | recorded_causes.keys()
            if expected_causes[cause] != recorded_causes[cause]
        },
    }


def located(study, run=-1):
    directions = study.scopes[0].directions
    return {
        (
            'at' if row.at is not None else 'in' if row.in_ is not None else 'out',
            row.at
            if row.at is not None
            else directions[row.in_ if row.in_ is not None else row.out],
            row.cause,
            row.priority,
        ): row.intervals
        for row in study.runs[run].loads[0].loss
    }


@pytest.mark.parametrize('selection', [True, ('B-Z',)])
def test_loss_on_failed_egress_then_at_inputs_and_sources(selection, monkeypatch):
    doc = model_document(
        ('X-B', 'Y-B', 'B-Z'),
        capacity=100,
        time='s',
        horizon=10,
        fib=3,
        detection=1,
        demands={
            'x': {'source': 'X', 'destination': 'Z', 'rate': 30},
            'y': {'source': 'Y', 'destination': 'Z', 'rate': 20},
            'own': {'source': 'B', 'destination': 'Z', 'rate': 5},
        },
    )
    doc['network']['nodes']['B']['fib_update_time'] = 1
    doc['failures'] = {'cut': {'links': 'B-Z', 'effect': 'down'}}
    doc['questions']['time']['outages'] = [{'failures': 'cut', 'start': 0}]

    original = frontend.loss_units
    checked = []

    def witness(model, edges, report):
        losses = original(model, edges, report)
        errors = balance_errors(model, edges, report, losses)
        assert not any(errors.values()), errors
        checked.append(losses)
        return losses

    monkeypatch.setattr(frontend, 'loss_units', witness)
    (study,) = attached(doc, selection=selection).studies
    expected = {
        ('out', ('B-Z', 'B', 'Z'), 'down', 0): ((0, 2, 55),),
        ('at', 'B', 'no_route', 0): ((2, 10, 5),),
        ('at', 'X', 'no_route', 0): ((4, 10, 30),),
        ('at', 'Y', 'no_route', 0): ((4, 10, 20),),
    }
    if selection is True:
        expected.update(
            {
                ('in', ('X-B', 'X', 'B'), 'no_route', 0): ((2, 4, 30),),
                ('in', ('Y-B', 'Y', 'B'), 'no_route', 0): ((2, 4, 20),),
            }
        )
    assert len(checked) == 4
    assert study.runs[-1].delivery is None
    assert located(study) == expected
    assert all(
        isinstance(interval, n.LossInterval)
        for series in located(study).values()
        for interval in series
    )
