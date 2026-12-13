"""Exact Sim results through model attachment and document read-back."""

import json
import os
from fractions import Fraction

import pytest

if os.environ.get('NETLAB_SIM_REQUIRE_MODEL'):
    import netlab_model as n
else:
    n = pytest.importorskip('netlab_model')

from netlab_sim.frontend import Outputs, run  # noqa: E402
from tests.adapters.test_model_frontend import model_document, with_fault  # noqa: E402


def _document_value(value):
    return str(value) if isinstance(value, Fraction) else dict(value)


@pytest.mark.parametrize(
    'full_window, volume',
    [(True, '1.60493825716049384'), (False, '1.19868825716049384')],
    ids=['decimal-full-window', 'outage-within-window'],
)
def test_exact_loss_attaches_and_round_trips_as_fraction_text(
    tmp_path, full_window, volume
):
    literal = '0.1234567890123456789'
    end = Fraction('0.12345678901234568')
    start = 0 if full_window else 0.03125
    horizon = end if full_window else 1
    doc = with_fault(
        model_document(
            ('A-B',),
            capacity=20,
            horizon='end' if full_window else horizon,
            fib=0,
            demands={'d': {'source': 'A', 'destination': 'B', 'rate': 13}},
        ),
        'A-B',
    )
    case = 1 if full_window else 0
    if not full_window:
        doc['questions']['time'].pop('failures')
        doc['questions']['time']['outages'] = [
            {'failures': 'cut', 'start': start, 'end': 'end'},
        ]
    source = tmp_path / 'model.yaml'
    source.write_text(
        json.dumps(doc)
        .replace('"end": "end"', '"end": ' + literal)
        .replace('"horizon": "end"', '"horizon": ' + literal)
    )
    model = n.read_model(source)
    from_mapping = n.build_model(json.loads(source.read_text()))
    assert n.view_digest(from_mapping) == n.view_digest(model)
    request = n.ask(model, 'time')
    assert request.time.horizon == horizon
    result = run(request)
    duration = Fraction(end) - Fraction(start)
    expected = 13 * duration
    assert expected == Fraction(volume)
    assert Fraction(float(expected)) != expected
    assert result.studies[0].runs[case].loss[0]['volume'] == expected
    (study,) = n.attach(model, request, result).studies
    assert study.value('lost', case) == expected
    assert study.value('downtime', case) == (duration,)
    target = tmp_path / 'exact-time.json'
    record = {
        'time_runs': [row.record() for row in study.runs],
        'results': study.records,
    }
    target.write_text(json.dumps(record, default=_document_value))
    written = json.loads(target.read_text())
    assert written['time_runs'][case]['loss'][0]['volume'] == str(expected)
    (reopened,) = n.read_results(target).time_studies
    assert reopened.value('lost', case) == expected
    assert reopened.value('downtime', case) == (duration,)


def test_e1_seconds_attaches_directly_with_exact_amounts():
    model = n.build_model(with_fault(model_document(), 'B-D'))
    request = n.ask(model, 'time')
    (study,) = n.attach(
        model, request, run(request, outputs=Outputs(tables_at=(0, 0.06)))
    ).studies
    assert study.value('lost', 1) == Fraction(1, 4)
    assert study.value('downtime', 1) == (Fraction(1, 20),)
    assert study.value('peak', 1) == Fraction(10, 11)
    assert study.value('convergence', 1) == Fraction(1, 20)
