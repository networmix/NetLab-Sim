"""Checkpoint the bound simulation at the idle boundary of a timed run.

Only typed agent timers may remain live. Unknown fields or pending work leave
the original simulation running and prevent reuse of that start.
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, fields, is_dataclass
from enum import Enum
from fractions import Fraction
from typing import Any, cast

from .._base import core
from .._model.entities import Device, Interface, Link
from .._model.igp import oracle_igp
from .._model.network import Network
from .._model.state import (
    NetworkState,
    PMap,
    StateDelta,
    _check_record_type,
    _ShardedPMap,
)
from .agents import _AgentTimer
from .simulation import Simulation
from .subscriptions import SubscriptionIndex, _Branch
from .transport import _Direction, _Session


class CheckpointUnavailable(Exception):
    pass


@dataclass(frozen=True, slots=True)
class _Value:
    kind: type
    rows: tuple
    param: Callable[[], Any] | int | None = None


class _Capture:
    def __init__(self) -> None:
        self._values: dict[int, Any] = {}
        self._records: dict[type, tuple[str, ...]] = {}

    def freeze(self, value: Any) -> Any:
        kind = type(value)
        if kind in (str, bytes, int, float, bool, type(None)):
            return value
        if kind is Fraction and type(value.numerator) is type(value.denominator) is int:
            return value
        if kind in (NetworkState, PMap, _ShardedPMap):
            return value
        if issubclass(kind, Enum) and kind.__module__.startswith('netlab_sim.'):
            return value
        identity = id(value)
        if identity in self._values:
            prior = self._values[identity]
            if prior is None:
                raise CheckpointUnavailable('cyclic runtime state')
            return prior
        self._values[identity] = None
        captured = self._capture(value, kind)
        self._values[identity] = captured
        return captured

    def _capture(self, value: Any, kind: type) -> Any:
        if kind in (dict, defaultdict):
            factory = value.default_factory if kind is defaultdict else None
            if factory not in (None, list, dict, set, int):
                raise CheckpointUnavailable(f'default factory {factory}')
            return _Value(
                kind,
                tuple((self.freeze(k), self.freeze(v)) for k, v in value.items()),
                factory,
            )
        if kind in (list, tuple, set, frozenset, deque):
            rows = tuple(self.freeze(v) for v in value)
            if kind in (tuple, frozenset) and all(
                a is b for a, b in zip(rows, value, strict=True)
            ):
                return value
            limit = value.maxlen if kind is deque else None
            return _Value(kind, rows, limit)
        if is_dataclass(value) and not isinstance(value, type):
            return self._record(value, kind)
        if kind in (SubscriptionIndex, StateDelta):
            names = (
                ('old', 'new', '_cache') if kind is StateDelta else ('devices', 'paths')
            )
            return _Value(
                kind, tuple((name, self.freeze(getattr(value, name))) for name in names)
            )
        raise CheckpointUnavailable(f'unknown value {kind.__module__}.{kind.__name__}')

    def _record(self, value: Any, kind: type) -> Any:
        params = kind.__dict__.get('__dataclass_params__')
        if params is None or not (
            params.frozen or kind in (_Branch, _Direction, _Session)
        ):
            raise CheckpointUnavailable(f'unsupported record {kind.__name__}')
        names = self._records.get(kind)
        if names is None:
            try:
                if params.frozen:
                    _check_record_type(kind, kind.__name__)
            except TypeError as error:
                raise CheckpointUnavailable(str(error)) from error
            self._records[kind] = names = tuple(field.name for field in fields(value))
        attributes = getattr(value, '__dict__', None)
        if attributes and attributes.keys() - set(names):
            raise CheckpointUnavailable(f'extra storage in {kind.__name__}')
        items = tuple(getattr(value, name) for name in names)
        rows = tuple(self.freeze(v) for v in items)
        if params.frozen and all(a is b for a, b in zip(rows, items, strict=True)):
            return value
        return _Value(kind, tuple(zip(names, rows, strict=True)))


class _Restore:
    def __init__(self) -> None:
        self._values: dict[int, Any] = {}

    def thaw(self, value: Any) -> Any:
        if not isinstance(value, _Value):
            return value
        identity = id(value)
        if identity not in self._values:
            self._values[identity] = self._restore(value)
        return self._values[identity]

    def _restore(self, value: _Value) -> Any:
        kind, rows, param = value.kind, value.rows, value.param
        if kind in (dict, defaultdict):
            pairs = ((self.thaw(k), self.thaw(v)) for k, v in rows)
            return (
                defaultdict(cast('Callable[[], Any] | None', param), pairs)
                if kind is defaultdict
                else dict(pairs)
            )
        if kind in (list, tuple, set, frozenset, deque):
            values = (self.thaw(v) for v in rows)
            return (
                deque(values, maxlen=cast('int | None', param))
                if kind is deque
                else kind(values)
            )
        result = object.__new__(kind)
        for name, row in rows:
            object.__setattr__(result, name, self.thaw(row))
        return result


# Configuration fields are rebuilt below. Everything else in these exact
# layouts belongs to the portable payload or to the calendar.
_LAYOUTS = {
    'sim': (
        'event_budget events_dispatched env network timeline stats bus steps agents transport pipeline',
        'env network timeline stats bus steps agents transport pipeline',
    ),
    'env': (
        '_now _queue _next_eid _active_proc _cancelled',
        '_queue _next_eid _active_proc _cancelled',
    ),
    'network': (
        '_state _locator_blocks seed clock on_delta sources agents _agent_undo admission '
        '_profile_placements q lsp_units debug_validate _dispatching _edits _batch_ops '
        '_handle_incarnation _batch_handles _handles _mac_base _simulation',
        'clock on_delta _simulation _handles lsp_units sources',
    ),
    'agents': (
        'sim active subscriptions _live _inboxes _inbox_counts _causes _captures _timers '
        '_published _rejections _kind',
        'sim _timers _kind',
    ),
    'transport': (
        'sim _kind _channels _owners _ports _sessions _indexed_transport _connection_deps '
        '_connection_owners _by_owner _by_device _plain _settled _touched _listener_devices '
        '_down_waiting _closed_ready _compact_ids _down_retention _inflight _dropped '
        '_lost_physical _rejected _inbox_rejected',
        'sim _kind',
    ),
    'pipeline': (
        'env tree kinds by_offset max_rounds on_settled round_time round_gen rounds_at_time '
        '_round_frontier successor scheduled round_end_scheduled last_origins suspended watcher',
        'env tree kinds by_offset on_settled watcher',
    ),
    'kind': (
        'offset priority name mode run affected delay after_run keep_deadline pending _heap _ticket '
        'retryable parked',
        'run affected delay after_run',
    ),
    'bus': ('env network _subscribers _waiters _queued', 'env network'),
    'stats': ('_sample_limit aggregates samples', ''),
    'timeline': (
        'events records keep_events keep_records dropped_events dropped_records deltas roots '
        'extract keep_reports keep_arrays initializing _seq round_of on_record',
        'round_of',
    ),
}


def _owner_fields(label: str, owner: Any) -> set[str]:
    declared, bound = _LAYOUTS[label]
    schema = set(declared.split())
    actual = vars(owner).keys()
    if actual != schema:
        raise CheckpointUnavailable(
            f'{label} fields changed: {sorted(actual ^ schema)}'
        )
    return schema - set(bound.split())


def _capture_owner(label: str, owner: Any, state: _Capture) -> tuple:
    portable = _owner_fields(label, owner)
    rows = []
    for name, value in vars(owner).items():
        if name not in portable:
            continue
        try:
            rows.append((name, state.freeze(value)))
        except CheckpointUnavailable as error:
            raise CheckpointUnavailable(f'{label}.{name}: {error}') from error
    return tuple(rows)


def _restore_owner(owner: Any, rows: tuple, state: _Restore) -> None:
    for name, value in rows:
        setattr(owner, name, state.thaw(value))


@dataclass(frozen=True, slots=True)
class _Calendar:
    entries: tuple[
        tuple[
            core.SimTime,
            core.EventPriority,
            int,
            tuple[tuple[str, str, int], str] | None,
        ],
        ...,
    ]
    timers: tuple[
        tuple[tuple[str, str, int], tuple[tuple[str, core.SimTime, int], ...]], ...
    ]
    next_eid: int
    cancelled: int

    @classmethod
    def from_sim(cls, sim: Simulation) -> _Calendar:
        owners = {}
        for agent, rows in sim.agents._timers.items():
            for name, (at, call) in rows.items():
                ev = call._event
                if ev in owners or ev.env is not sim.env:
                    raise CheckpointUnavailable('timer alias or foreign environment')
                owners[ev] = (agent, name, at)
        entries = []
        owned = {}
        ids = set()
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
                entries.append((at, priority, eid, None))
                continue
            owner = owners.pop(ev, None)
            if (
                owner is None
                or owner[2] != at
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
            owned[ev] = eid
            entries.append((at, priority, eid, owner[:2]))
        if owners or sum(entry[3] is None for entry in entries) != sim.env._cancelled:
            raise CheckpointUnavailable('calendar accounting differs')
        return cls(
            tuple(entries),
            tuple(
                (
                    agent,
                    tuple(
                        (name, at, owned[call._event])
                        for name, (at, call) in rows.items()
                    ),
                )
                for agent, rows in sim.agents._timers.items()
            ),
            sim.env._next_eid,
            sim.env._cancelled,
        )

    def install(self, sim: Simulation) -> None:
        env = sim.env
        calls = {}
        for at, priority, eid, owner in self.entries:
            ev = core.Event(env)
            ev._ok = ev._triggered = True
            if owner is None:
                ev.callbacks = None
            else:
                agent, name = owner
                ev.callbacks = [
                    core._CallCallback(_AgentTimer(sim.agents, agent, name))
                ]
                calls[eid] = core.Call(ev)
            env._queue.append((at, priority, eid, ev))
        env._next_eid = self.next_eid
        env._cancelled = self.cancelled
        sim.agents._timers = {
            agent: {name: (at, calls[eid]) for name, at, eid in rows}
            for agent, rows in self.timers
        }


def _owners(sim: Simulation) -> list[tuple[str, Any]]:
    common = [('sim', sim), ('env', sim.env)]
    common.extend(
        (name, getattr(sim, name))
        for name in ('agents', 'transport', 'pipeline', 'bus', 'stats', 'timeline')
    )
    common.extend(('kind', kind) for kind in sim.pipeline.kinds)
    return common


@dataclass(frozen=True, slots=True)
class _HandleState:
    cache_key: tuple
    kind: type
    key: tuple
    generation: int
    valid: bool
    incarnation: int

    @classmethod
    def capture(cls, network: Network) -> tuple[_HandleState, ...]:
        result = []
        for cache_key, handle in network._handles.items():
            kind = type(handle)
            if (
                kind not in (Device, Interface, Link)
                or vars(handle)
                or handle.network is not network
            ):
                raise CheckpointUnavailable('unknown network handle')
            result.append(
                cls(
                    cache_key,
                    kind,
                    handle.key,
                    handle.generation,
                    handle._valid,
                    handle._incarnation,
                )
            )
        return tuple(result)

    def bind(self, network: Network) -> None:
        handle = self.kind(network, self.key, self.generation)
        handle._valid = self.valid
        handle._incarnation = self.incarnation
        network._handles[self.cache_key] = handle


@dataclass(frozen=True, slots=True)
class SimulationCheckpoint:
    _network: tuple
    _payload: tuple
    _calendar: _Calendar
    _handles: tuple[_HandleState, ...]

    @classmethod
    def capture(cls, sim: Simulation, template: Network) -> SimulationCheckpoint:
        # Agents and route sources must declare compatible state owners. A
        # plug-in's own instance may be mutable even when its published state
        # has been admitted to the immutable tree.
        cls._require_idle(sim, template)
        state = _Capture()
        return cls(
            _capture_owner('network', sim.network, state),
            tuple(_capture_owner(name, owner, state) for name, owner in _owners(sim)),
            _Calendar.from_sim(sim),
            _HandleState.capture(sim.network),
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
            pipeline.suspended
            or pipeline.successor
            or pipeline.scheduled
            or pipeline.round_end_scheduled
            or any(
                kind.pending or kind.parked or kind.retryable for kind in pipeline.kinds
            )
        ):
            raise CheckpointUnavailable('derivations are pending')

    def restore(self, template: Network) -> Simulation:
        network = Network()
        state = _Restore()
        _restore_owner(network, self._network, state)
        if network.agents.keys() != template.agents.keys() or any(
            template.agents[key] is not agent for key, agent in network.agents.items()
        ):
            raise CheckpointUnavailable('agent registry changed')
        network.lsp_units = template.lsp_units
        network.sources = list(template.sources)
        env = core.Environment()
        sim = Simulation.__new__(Simulation)
        sim._bind(env, network)
        if _owner_fields('network', network) != {name for name, _ in self._network}:
            raise CheckpointUnavailable('network payload changed')
        owners = _owners(sim)
        if len(owners) != len(self._payload):
            raise CheckpointUnavailable('runtime owners changed')
        for (label, owner), rows in zip(owners, self._payload, strict=True):
            if _owner_fields(label, owner) != {name for name, _ in rows}:
                raise CheckpointUnavailable(f'{label} payload changed')
            _restore_owner(owner, rows, state)
        for handle in self._handles:
            handle.bind(network)
        self._calendar.install(sim)
        return sim
