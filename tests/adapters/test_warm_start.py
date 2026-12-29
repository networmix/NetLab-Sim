"""Model time runs after a restored protocol start."""

import os

import pytest

if os.environ.get('NETLAB_SIM_REQUIRE_MODEL'):
    import netlab_model as n
else:
    n = pytest.importorskip('netlab_model')

from netlab_sim import frontend  # noqa: E402
from netlab_sim._adapter import ModelNetwork  # noqa: E402
from netlab_sim._base import core  # noqa: E402
from netlab_sim._runtime.agents import _AgentTimer  # noqa: E402
from netlab_sim._runtime.checkpoint import (  # noqa: E402
    CheckpointUnavailable,
    SimulationCheckpoint,
)
from tests.adapters.test_open_r_questions import TRIANGLE, standalone  # noqa: E402


def request_with_choices():
    doc = standalone(TRIANGLE, {})
    doc['failures']['choice'] = {'any': 1, 'links': ['S-A', 'S-D'], 'effect': 'down'}
    doc['questions']['time']['failures'] = 'choice'
    return n.ask(n.build_model(doc), 'time')


def calendar(sim):
    rows = []
    for at, priority, eid, event in sim.env._queue:
        callbacks = event.callbacks or ()
        timers = tuple(
            (cb.action.key, cb.action.name)
            for cb in callbacks
            if isinstance(cb, core._CallCallback) and isinstance(cb.action, _AgentTimer)
        )
        rows.append((at, priority, eid, event.callbacks is None, timers))
    return sim.env._next_eid, sim.env._cancelled, tuple(rows)


@pytest.mark.parametrize('budget', [None, 2])
def test_restored_start_preserves_the_calendar_and_answers(monkeypatch, budget):
    request = request_with_choices()
    outputs = frontend.Outputs(
        delivery=True, recovery=True, fullest=True, loads=True, tables_at=(0, 100)
    )
    bound = ModelNetwork.require_routing_timers
    starts = []
    restores = []

    def observe(model, sim):
        starts.append(calendar(sim))
        return bound(model, sim)

    restore = SimulationCheckpoint.restore

    def restored(self, template):
        sim = restore(self, template)
        restores.append(sim)
        return sim

    monkeypatch.setattr(ModelNetwork, 'require_routing_timers', observe)
    monkeypatch.setattr(SimulationCheckpoint, 'restore', restored)
    candidate = frontend.run(request, outputs=outputs, event_budget=budget)
    candidate_starts = starts.copy()
    assert len(restores) == len(candidate_starts) - 1 >= 1
    assert any(row[4] for row in candidate_starts[0][2])

    monkeypatch.setattr(frontend._Starts, 'keep', lambda *args: None)
    starts.clear()
    cold = frontend.run(request, outputs=outputs, event_budget=budget)
    assert starts == candidate_starts
    assert candidate.studies == cold.studies


def test_unknown_callback_keeps_the_original_warmed_simulation(monkeypatch):
    request = request_with_choices()
    warm = frontend._warm_up
    warmed = []
    seen = []

    def add_callback(sim, tunnels, protocol):
        error = warm(sim, tunnels, protocol)
        assert error is None
        warmed.append(sim)
        sim.env.call_at(10000, lambda: None)
        return error

    bound = ModelNetwork.require_routing_timers

    def observe(model, sim):
        seen.append(sim)
        return bound(model, sim)

    monkeypatch.setattr(frontend, '_warm_up', add_callback)
    monkeypatch.setattr(ModelNetwork, 'require_routing_timers', observe)
    frontend.run(request)
    assert len(seen) >= 2
    assert seen == warmed


def test_unavailable_restore_warms_the_current_run(monkeypatch):
    request = request_with_choices()
    expected = frontend.run(request)
    warm = frontend._warm_up
    warmed = []
    attempted = []

    def observe(*args):
        warmed.append(args[0])
        return warm(*args)

    def unavailable(self, template):
        attempted.append(template)
        raise CheckpointUnavailable('changed runtime layout')

    monkeypatch.setattr(frontend, '_warm_up', observe)
    monkeypatch.setattr(SimulationCheckpoint, 'restore', unavailable)
    actual = frontend.run(request)
    assert len(attempted) == len(warmed) - 1 >= 1
    assert actual.studies == expected.studies
