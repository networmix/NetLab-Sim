"""Resume a settled Model time run with fresh runtime owners."""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast

from netlab_sim._base import core
from netlab_sim._model import contracts as c
from netlab_sim._model.igp import oracle_igp
from netlab_sim._model.network import Network

from .agents import _AgentTimer
from .simulation import Simulation
from .transport import _Session


class CheckpointUnavailable(Exception):
    pass


@dataclass(frozen=True, slots=True)
class _Timer:
    at: core.SimTime
    eid: int
    owner: tuple[str, str, int]
    name: str


@dataclass(frozen=True, slots=True)
class _Calendar:
    timers: tuple[_Timer, ...]
    next_eid: int

    @classmethod
    def from_sim(cls, sim: Simulation) -> _Calendar:
        owners = {}
        for agent, rows in sim.agents._timers.items():
            for name, (at, call) in rows.items():
                ev = call._event
                if ev in owners or ev.env is not sim.env:
                    raise CheckpointUnavailable('timer alias or foreign environment')
                owners[ev] = (agent, name, at)
        timers = []
        ids = set()
        cancelled = 0
        for at, priority, eid, ev in sim.env._queue:
            if eid in ids or not 0 <= eid < sim.env._next_eid:
                raise CheckpointUnavailable('invalid calendar event id')
            ids.add(eid)
            if (
                type(ev) is not core.Event
                or ev.env is not sim.env
                or not ev._ok
                or not ev._triggered
                or ev._defused
                or ev._value is not None
            ):
                raise CheckpointUnavailable(f'calendar event {type(ev).__name__}')
            if ev.callbacks is None:
                if ev in owners:
                    raise CheckpointUnavailable('cancelled timer remains armed')
                cancelled += 1
                continue
            owner = owners.pop(ev, None)
            if (
                owner is None
                or owner[2] != at
                or not sim.env.now <= at < core.Infinity
                or len(ev.callbacks) != 1
                or priority != core.NORMAL
            ):
                raise CheckpointUnavailable('calendar event without a supported owner')
            callback = ev.callbacks[0]
            action = (
                cast(core._CallCallback, callback).action
                if type(callback) is core._CallCallback
                else None
            )
            if type(action) is not _AgentTimer:
                raise CheckpointUnavailable('unknown calendar callback')
            timer = cast(_AgentTimer, action)
            if timer.runtime is not sim.agents or (timer.key, timer.name) != owner[:2]:
                raise CheckpointUnavailable(
                    'calendar callback differs from its timer owner'
                )
            timers.append(_Timer(at, eid, timer.key, timer.name))
        if owners or cancelled != sim.env._cancelled:
            raise CheckpointUnavailable('calendar accounting differs')
        return cls(
            tuple(sorted(timers, key=lambda timer: timer.eid)), sim.env._next_eid
        )

    def install(self, sim: Simulation) -> None:
        for timer in self.timers:
            sim.env._next_eid = timer.eid
            action = _AgentTimer(sim.agents, timer.owner, timer.name)
            call = sim.env.call_at(timer.at, action)
            sim.agents._timers.setdefault(timer.owner, {})[timer.name] = (
                timer.at,
                call,
            )
        sim.env._next_eid = self.next_eid


@dataclass(frozen=True, slots=True)
class SimulationCheckpoint:
    _network: Network
    _calendar: _Calendar
    _event_budget: int | None
    _sessions: tuple[tuple[int, int, int], ...]
    _settled: tuple[tuple[int, c.ConnectionState], ...]
    _plain: frozenset[int]

    @classmethod
    def capture(cls, sim: Simulation, template: Network) -> SimulationCheckpoint:
        cls._require_idle(sim, template)
        calendar = _Calendar.from_sim(sim)
        transport = sim.transport
        return cls(
            sim.network.fork(),
            calendar,
            sim.event_budget,
            tuple(
                (cid, session.directions[0].seq, session.directions[1].seq)
                for cid, session in transport._sessions.items()
            ),
            tuple(transport._settled.items()),
            frozenset(transport._plain),
        )

    @staticmethod
    def _require_idle(sim: Simulation, template: Network) -> None:
        network = sim.network
        if (
            sim.env.now != 0
            or sim.events_dispatched != 0
            or sim.env.active_process is not None
            or sim.steps is not None
            or sim.pipeline.watcher is not None
            or network._edits is not None
            or network._batch_handles
            or network._agent_undo
            or network._dispatching
            or network._profile_placements is not None
            or network.on_delta != [sim.transport._committed, sim._on_delta]
            or network.lsp_units is not template.lsp_units
            or len(network.sources) != len(template.sources)
            or any(
                a is not b
                for a, b in zip(network.sources, template.sources, strict=False)
            )
            or any(source is not oracle_igp for source in network.sources)
            or network.agents.keys() != template.agents.keys()
            or any(
                template.agents[key] is not agent
                for key, agent in network.agents.items()
            )
        ):
            raise CheckpointUnavailable(
                'simulation is not at a supported idle boundary'
            )
        if (
            sim.bus._subscribers
            or sim.bus._waiters
            or sim.bus._queued
            or sim.timeline.on_record
        ):
            raise CheckpointUnavailable('a run observer is already attached')
        if not sim.agents._checkpoint_idle() or not sim.transport._checkpoint_idle():
            raise CheckpointUnavailable('agent or transport work is pending')
        pipeline = sim.pipeline
        if (
            not sim._pending_derivations.idle()
            or pipeline.round_time == sim.env.now
            or pipeline.suspended
            or pipeline.successor
            or pipeline.scheduled
            or pipeline.round_end_scheduled
            or any(
                kind.pending or kind.parked or kind.retryable for kind in pipeline.kinds
            )
        ):
            raise CheckpointUnavailable('derivations are pending')

    def restore(self, template: Network) -> Simulation:
        saved = self._network
        if (
            saved.agents.keys() != template.agents.keys()
            or any(
                template.agents[key] is not agent for key, agent in saved.agents.items()
            )
            or saved.lsp_units is not template.lsp_units
            or saved.sources != template.sources
        ):
            raise CheckpointUnavailable('network bindings changed')
        sim = Simulation.__new__(Simulation)
        sim._bind(
            core.Environment(),
            saved.fork(),
            event_budget=self._event_budget,
            keep_roots=1,
            keep_records=0,
            keep_events=0,
            keep_arrays=False,
        )
        sim.agents._live = {
            (device, name): sim.state.devices[device].agents[name].generation
            for device, name in sim.network.agents
        }
        self._calendar.install(sim)
        sim.timeline.baseline(sim.env.now, sim.state)
        transport = sim.transport
        for cid, a_seq, b_seq in self._sessions:
            session = transport._sessions[cid] = _Session()
            a, b = session.directions
            a.seq, b.seq = a_seq, b_seq
        transport._index(sim.state.transport)
        transport._settled = dict(self._settled)
        transport._plain = set(self._plain)
        return sim
