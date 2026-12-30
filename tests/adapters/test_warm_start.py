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
from netlab_sim._runtime.simulation import Simulation  # noqa: E402
from tests.adapters import test_bgp_questions as bgp  # noqa: E402
from tests.adapters import test_tunnel_questions as mesh  # noqa: E402
from tests.adapters.test_open_r_questions import TRIANGLE, standalone  # noqa: E402


def request_with_choices():
    doc = standalone(TRIANGLE, {})
    doc['failures']['choice'] = {'any': 1, 'links': ['S-A', 'S-D'], 'effect': 'down'}
    doc['questions']['time']['failures'] = 'choice'
    return n.ask(n.build_model(doc), 'time')


def calendar(sim):
    rows = []
    for at, priority, eid, event in sorted(sim.env._queue):
        if event.callbacks is None:
            continue
        timers = tuple(
            (cb.action.key, cb.action.name)
            for cb in event.callbacks
            if isinstance(cb, core._CallCallback) and isinstance(cb.action, _AgentTimer)
        )
        rows.append((at, priority, eid, timers))
    return sim.env._next_eid, tuple(rows)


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
    assert candidate_starts[0][1] and all(row[3] for row in candidate_starts[0][1])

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


def compare_starts(monkeypatch, request, *, controller=None):
    outputs = frontend.Outputs(
        delivery=True, recovery=True, fullest=True, loads=True, tables_at=(0, 100)
    )
    restored = []
    runs = []
    original_restore = SimulationCheckpoint.restore
    check_timers = ModelNetwork.require_routing_timers

    def restore(self, template):
        sim = original_restore(self, template)
        restored.append(sim)
        return sim

    def observe_run(model, sim):
        runs.append(sim)
        return check_timers(model, sim)

    monkeypatch.setattr(SimulationCheckpoint, 'restore', restore)
    monkeypatch.setattr(ModelNetwork, 'require_routing_timers', observe_run)

    def solve():
        return frontend.run(
            request,
            controller=None if controller is None else controller(),
            repeatable_controller=controller is not None,
            outputs=outputs,
        )

    shared = solve()
    counts = tuple(sim.events_dispatched for sim in runs)
    with monkeypatch.context() as cold:
        cold.setattr(frontend._Starts, 'keep', lambda *args: None)
        runs.clear()
        own = solve()
    assert shared.studies == own.studies
    assert shared.native == own.native
    assert shared.load_size_limit == own.load_size_limit
    assert len(counts) == sum(len(study.runs) for study in shared.studies)
    assert counts == tuple(sim.events_dispatched for sim in runs)
    return restored


def test_bgp_restart_with_shared_start(monkeypatch):
    doc = bgp.document(bgp.EXITS, {'X': (0, 500)})
    doc['domains']['net']['forwarding']['igp'] = 'open_r'
    doc['failures']['choice'] = {'any': 1, 'links': ['R-E1', 'R-E2'], 'effect': 'down'}
    doc['questions']['time']['failures'] = 'choice'
    request = n.ask(n.build_model(doc), 'time')
    restored = compare_starts(monkeypatch, request)
    assert len(restored) == 2
    assert restored[0].transport._plain is not restored[1].transport._plain


def test_repeatable_mesh_with_shared_start(monkeypatch):
    choice = {'any': 1, 'links': ['P1-E1', 'P2-E2'], 'effect': 'down'}
    doc = mesh.document(choice, failures='cut', horizon=35000)
    model = n.build_model(doc)
    request = n.ask(model, 'loss')
    warmed = []
    reused = []
    warm_up = frontend._warm_up
    build_control = frontend.TunnelControl.__init__

    def observe_warm_up(sim, tunnels, protocol):
        status = warm_up(sim, tunnels, protocol)
        assert tunnels is not None and status is None
        warmed.append(tunnels.known)
        return status

    def observe_controller(self, model, sim, controller, settled=None, **options):
        build_control(self, model, sim, controller, settled, **options)
        if settled is not None:
            reused.append(self.known)

    monkeypatch.setattr(frontend, '_warm_up', observe_warm_up)
    monkeypatch.setattr(frontend.TunnelControl, '__init__', observe_controller)
    restored = compare_starts(
        monkeypatch, request, controller=lambda: mesh.Controller(model)
    )
    assert len(restored) == 2
    assert warmed and warmed[0] != ((), ())
    assert reused == [warmed[0]] * len(restored)


def test_agent_starts_follow_the_initial_offer_of_each_run(monkeypatch):
    doc = standalone(TRIANGLE, {})
    demand = next(iter(doc['demands'].values()))
    demand['scale'] = {'mean': 1, 'distribution': 'lognormal', 'sigma': 0.45}
    doc['questions']['time'].update(iterations=3, seed=1)
    request = n.ask(n.build_model(doc), 'time')
    offers = [
        request.run_amounts(0, i) for i in range(len(request.studies[0].time_runs))
    ]
    assert len(set(offers)) == len(offers) >= 3
    assert not compare_starts(monkeypatch, request)


@pytest.mark.parametrize(
    'field, work',
    [
        ('fib_waiting', {'router': {'bgp'}}),
        ('deferred_l3', {'router'}),
        ('restarting', {'router'}),
        ('carrier_origins', {('router', 'port'): (0, None)}),
    ],
)
def test_deferred_derivation_prevents_snapshot(field, work):
    model = ModelNetwork(request_with_choices())
    template = model.network
    sim = Simulation(core.Environment(initial_time=-frontend._WARM_UP), template.fork())
    assert frontend._warm_up(sim, None, 'Open/R') is None
    SimulationCheckpoint.capture(sim, template)
    getattr(sim._pending_derivations, field).update(work)
    with pytest.raises(CheckpointUnavailable, match='derivations are pending'):
        SimulationCheckpoint.capture(sim, template)
