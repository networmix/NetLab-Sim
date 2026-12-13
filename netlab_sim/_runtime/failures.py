"""Failure sets, timed faults and reproducible sources.

An entity is ``('device' | 'link' | 'risk_group', name)``. Groups contain
entities (including other groups) and are expanded once by the registry.
Times are seconds.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from itertools import combinations
from typing import TYPE_CHECKING, Any

from netlab_sim import _core as core
from netlab_sim._core import SimTime
from netlab_sim._model import derive
from netlab_sim._runtime.pipeline import StageEvent

if TYPE_CHECKING:
    from netlab_sim._model.network import Network
    from netlab_sim._runtime.simulation import Simulation

Entity = tuple[str, str]
Target = Entity | tuple[str, str, str]


def _targets(values: Iterable[Target]) -> tuple[Target, ...]:
    out: set[Target] = set()
    for value in values:
        if (
            len(value) == 3
            and value[0] == 'direction'
            and all(isinstance(part, str) for part in value)
        ):
            out.add(value)
        elif len(value) == 2:
            out.update(_entities((value,)))
        else:
            raise ValueError(f'invalid fault target: {value!r}')
    return tuple(sorted(out))


def _entities(values: Iterable[Entity]) -> tuple[Entity, ...]:
    out = set()
    for kind, name in values:
        if kind not in ('device', 'link', 'risk_group') or not isinstance(name, str):
            raise ValueError(f'invalid failure entity: {(kind, name)!r}')
        out.add((kind, name))
    return tuple(sorted(out))


def _nonnegative(value: float, name: str) -> None:
    if not math.isfinite(value) or value < 0:
        raise ValueError(f'{name} must be finite and >= 0')


def derive_seed(master: int, kind: str, name: str) -> int:
    """Derive the reproducible seed of an entity renewal stream."""
    digest = hashlib.sha256(f'{master}:sim:{kind}:{name}'.encode()).digest()
    return int.from_bytes(digest[:4], 'big') & 0x7FFFFFFF


@dataclass(frozen=True, slots=True)
class FailureSet:
    excluded_nodes: tuple[str, ...] = ()
    excluded_links: tuple[str, ...] = ()
    risk_groups: tuple[str, ...] = ()
    occurrence_count: int = 1

    def __post_init__(self) -> None:
        for field in ('excluded_nodes', 'excluded_links', 'risk_groups'):
            values = getattr(self, field)
            # A sequence is read once here; an iterator would be spent by
            # the check and leave the case healthy.
            if (
                isinstance(values, str)
                or not isinstance(values, Sequence)
                or any(not isinstance(v, str) for v in values)
            ):
                raise ValueError(
                    f'{field}: expected a sequence of name strings, got {values!r}'
                )
            object.__setattr__(self, field, tuple(sorted(set(values))))
        if not isinstance(self.occurrence_count, int) or self.occurrence_count < 1:
            raise ValueError('occurrence_count must be a positive integer')

    @property
    def entities(self) -> tuple[Entity, ...]:
        return tuple(
            [('device', n) for n in self.excluded_nodes]
            + [('link', n) for n in self.excluded_links]
            + [('risk_group', n) for n in self.risk_groups]
        )

    @property
    def failure_id(self) -> str:
        if self.risk_groups:
            raise ValueError('resolve risk groups before computing failure_id')
        # The baseline has no failure ID.
        if not self.excluded_nodes and not self.excluded_links:
            return ''
        # JSON arrays keep names apart whatever characters they contain.
        payload = json.dumps([self.excluded_nodes, self.excluded_links])
        return hashlib.blake2s(payload.encode(), digest_size=8).hexdigest()

    def resolve(self, groups: Mapping[str, Iterable[Entity]]) -> FailureSet:
        entities = expand_entities(self.entities, groups)
        return FailureSet(
            tuple(n for k, n in entities if k == 'device'),
            tuple(n for k, n in entities if k == 'link'),
            occurrence_count=self.occurrence_count,
        )


def resolve_groups(
    groups: Mapping[str, Iterable[Entity]],
) -> dict[str, tuple[Entity, ...]]:
    """Copy and expand a group graph, rejecting unknown groups and cycles."""
    raw = {name: _entities(members) for name, members in groups.items()}
    resolved: dict[str, tuple[Entity, ...]] = {}
    visiting: set[str] = set()

    def visit(name: str) -> tuple[Entity, ...]:
        if name in resolved:
            return resolved[name]
        if name in visiting:
            raise ValueError(f'cyclic risk group: {name}')
        if name not in raw:
            raise ValueError(f'unknown risk group: {name}')
        visiting.add(name)
        members: set[Entity] = set()
        for kind, key in raw[name]:
            members.update(visit(key) if kind == 'risk_group' else ((kind, key),))
        visiting.remove(name)
        resolved[name] = tuple(sorted(members))
        return resolved[name]

    for name in sorted(raw):
        visit(name)
    return resolved


def expand_entities(
    entities: Iterable[Entity], groups: Mapping[str, Iterable[Entity]]
) -> tuple[Entity, ...]:
    out: set[Entity] = set()
    for kind, name in _entities(entities):
        if kind == 'risk_group':
            if name not in groups:
                raise ValueError(f'unknown risk group: {name}')
            out.update(groups[name])
        else:
            out.add((kind, name))
    return tuple(sorted(out))


@dataclass(frozen=True, slots=True)
class FaultEvent:
    entities: tuple[Target, ...]
    start: float
    duration: float | None = None
    effect: str = 'down'

    def __post_init__(self) -> None:
        object.__setattr__(self, 'entities', _targets(self.entities))
        if self.effect not in ('down', 'drop'):
            raise ValueError(f'unknown fault effect: {self.effect!r}')
        if self.effect == 'down' and any(len(target) != 2 for target in self.entities):
            raise ValueError('directional down faults are not supported')
        _nonnegative(self.start, 'start')
        if self.duration is not None:
            _nonnegative(self.duration, 'duration')
            end = self.start + self.duration
            _nonnegative(end, 'end')
            if self.duration and end == self.start:
                raise ValueError('positive fault duration must advance the clock')


@dataclass(frozen=True, slots=True)
class Drain:
    target: Target
    action: str = 'exclude'
    metric: int = 0

    def __post_init__(self) -> None:
        _targets((self.target,))
        if self.action not in ('exclude', 'metric', 'last_resort'):
            raise ValueError(f'unknown drain action: {self.action!r}')
        if (
            not isinstance(self.metric, int)
            or self.metric < 0
            or (self.action != 'metric' and self.metric != 0)
        ):
            raise ValueError(f'invalid metric for drain action {self.action!r}')


@dataclass(frozen=True, slots=True)
class DrainEvent:
    drain: Drain
    start: float
    duration: float | None = None

    def __post_init__(self) -> None:
        _nonnegative(self.start, 'start')
        if self.duration is not None:
            _nonnegative(self.duration, 'duration')
            end = self.start + self.duration
            _nonnegative(end, 'end')
            if end <= self.start:
                raise ValueError('drain duration must advance the clock')


@dataclass(frozen=True, slots=True)
class _Effect:
    dropped: int
    excluded: int
    last_resort: int
    metrics: tuple[int, int]


class LeaseRegistry:
    """One registry per simulation; independent sources share entity leases.

    The first lease saves the original state, and the last restores it.
    An already-disabled entity therefore stays disabled after a repair.
    External direct fail/restore calls during a lease are outside this contract.
    """

    def __init__(
        self,
        sim: Simulation,
        *,
        risk_groups: Mapping[str, Iterable[Entity]] | None = None,
    ) -> None:
        self.sim = sim
        self.risk_groups = resolve_groups(risk_groups or {})
        self.counts: dict[Entity, int] = {}
        self._original: dict[Entity, bool] = {}
        self._leases: dict[int, tuple[Entity, ...]] = {}
        self._next = 0
        self.history: list[tuple[SimTime, int]] = [(sim.env.now, 0)]
        self.trace: list[FaultEvent] = []
        self.fault_events = 0
        self._drop_facts: dict[Target, tuple[float | str, tuple[Target, ...]]] = {}
        self._drop_counts: Counter[Target] = Counter()
        self._drop_since: dict[Target, SimTime] = {}
        self._mitigated: set[Target] = set()
        self._drop_ticks: dict[SimTime, list[tuple[Target, int]]] = {}
        self._drop_due: dict[SimTime, set[Target]] = {}
        self._drop_starts: Counter[SimTime] = Counter()
        self._active_drains: dict[object, tuple[Drain, ...]] = {}
        self._effects: dict[Entity, _Effect] = {}
        self._drain_ticks: dict[SimTime, dict[object, tuple[Drain, ...]]] = {}

    def resolve(self, entities: Iterable[Entity]) -> tuple[Entity, ...]:
        net = self.sim.network
        out = set()
        for kind, name in expand_entities(entities, self.risk_groups):
            if kind == 'link':
                _ = net.link(name).node  # Validate before scheduling any events.
            else:
                _ = net.device(name).node
            out.add((kind, name))
        return tuple(sorted(out))

    @property
    def active_leases(self) -> tuple[int, ...]:
        """Live tokens, including acquisitions whose post-commit observer raised."""
        return tuple(sorted(self._leases))

    def acquire(self, entities: Iterable[Entity]) -> int:
        members = self.resolve(entities)
        token = self._next
        self._next += 1
        net = self.sim.network
        previous = {entity: self.counts.get(entity, 0) for entity in members}
        originals = {
            (kind, name): net.device(name).enabled
            if kind == 'device'
            else bool(net.link(name).state)
            for kind, name in members
            if previous[(kind, name)] == 0
        }
        old = net.state
        entered = False
        try:
            with net.batch():
                entered = True
                for kind, name in originals:
                    if kind == 'device':
                        net.device(name).configure(enabled=False)
                    else:
                        net.link(name).fail()
                # Publish registry state before the batch dispatches observers.
                self._leases[token] = members
                self._original.update(originals)
                for entity, count in previous.items():
                    self.counts[entity] = count + 1
        except BaseException:
            if not entered or net.state is old:
                # A rejected batch did not commit. Undo only this lease's edits.
                self._leases.pop(token, None)
                for entity, count in previous.items():
                    if count:
                        self.counts[entity] = count
                    else:
                        self.counts.pop(entity, None)
                        self._original.pop(entity, None)
            else:
                # Network commits before observer dispatch; preserve the lease.
                self.history.append((self.sim.env.now, len(self.counts)))
            raise
        self.history.append((self.sim.env.now, len(self.counts)))
        return token

    def release(self, token: int) -> None:
        """Release once; retrying a consumed token is harmless after an error."""
        if token not in self._leases:
            if 0 <= token < self._next:
                return
            raise KeyError(token)
        members = self._leases[token]
        previous = {entity: self.counts[entity] for entity in members}
        originals = {
            entity: self._original[entity]
            for entity, count in previous.items()
            if count == 1
        }
        net = self.sim.network
        old = net.state
        entered = False
        try:
            with net.batch():
                entered = True
                for (kind, name), was_up in originals.items():
                    if kind == 'device':
                        net.device(name).configure(enabled=was_up)
                    elif was_up:
                        net.link(name).restore()
                del self._leases[token]
                for entity, count in previous.items():
                    if count > 1:
                        self.counts[entity] = count - 1
                    else:
                        del self.counts[entity]
                        del self._original[entity]
        except BaseException:
            if not entered or net.state is old:
                self._leases[token] = members
                self.counts.update(previous)
                self._original.update(originals)
            else:
                self.history.append((self.sim.env.now, len(self.counts)))
            raise
        self.history.append((self.sim.env.now, len(self.counts)))

    def schedule(
        self,
        events: Iterable[FaultEvent],
        *,
        mitigation_time: Mapping[Target, float | str] | None = None,
        drain: Mapping[Target, str] | None = None,
    ) -> None:
        # Validate all consequences before scheduling. Keep the authored cause
        # in the trace, even when it expands to multiple circuit leases.
        prepared = sorted(events, key=lambda e: (e.start, e.entities))
        facts = dict(self._drop_facts)
        for event in prepared:
            if event.start < self.sim.env.now:
                raise ValueError('cannot schedule a fault in the past')
            if event.effect == 'drop':
                checked = dict(facts) if event.duration == 0 else facts
                for entity in event.entities:
                    self._validate_drop(
                        entity, event.start, checked, mitigation_time or {}, drain or {}
                    )
            else:
                self.resolve(entity for entity in event.entities if len(entity) == 2)
        self._drop_facts = facts
        for event in prepared:
            if event.duration == 0:
                continue
            self.trace.append(event)
            if event.effect == 'down':
                self.sim.at(event.start, lambda event=event: self._start(event))
            else:
                self._drop_starts[event.start] += 1
                self._drop_tick(event.start).extend(
                    (entity, 1) for entity in event.entities
                )
                if event.duration is not None:
                    self._drop_tick(event.start + event.duration).extend(
                        (entity, -1) for entity in event.entities
                    )

    def _validate_drop(
        self,
        entity: Target,
        start: float,
        facts: dict[Target, tuple[float | str, tuple[Target, ...]]],
        mitigation_time: Mapping[Target, float | str],
        drain: Mapping[Target, str],
    ) -> None:
        if entity not in mitigation_time:
            raise ValueError(f'missing-fact: mitigation_time for {entity!r}')
        delay = mitigation_time[entity]
        if delay != 'never':
            if isinstance(delay, str):
                raise ValueError(f'invalid mitigation_time for {entity!r}: {delay!r}')
            _nonnegative(delay, f'mitigation_time for {entity!r}')
            _nonnegative(start + delay, f'mitigation deadline for {entity!r}')
            if delay and start + delay == start:
                raise ValueError(
                    f'mitigation_time for {entity!r} must advance the clock'
                )
            if drain.get(entity) != 'exclude':
                raise ValueError(f'no-drain-policy: {entity!r} requires exclude')
        net = self.sim.network
        consequences = self._resolve_target(entity)
        root = net.state
        for target in consequences:
            kind, name = target[:2]
            if kind == 'device':
                continue
            for device, iface in net.link(name).endpoints:
                dev = root.devices[device]
                bundle = dev.interfaces[iface].config.aggregate_id
                if bundle is not None and any(
                    ('link', wire.id) not in consequences
                    and (
                        len(target) == 2
                        or ('direction', wire.id, target[2]) not in consequences
                    )
                    for member in derive.bundle_members(dev, bundle)
                    if (wire := derive.link_of(root, device, member.name)) is not None
                ):
                    raise ValueError(
                        f'release-1: partial circuit drop of {entity!r} on {device}:{bundle}'
                    )
        fact = delay, consequences
        if entity in facts and facts[entity] != fact:
            raise ValueError(f'conflicting drop facts for {entity!r}')
        facts[entity] = fact

    def _resolve_target(self, target: Target) -> tuple[Target, ...]:
        if len(target) == 2:
            return self.resolve((target,))
        _, link, sender = target
        net = self.sim.network
        net.link(link).edge(sender)
        return (('direction', link, sender),)

    def _drop_tick(self, time: SimTime) -> list[tuple[Target, int]]:
        if time not in self._drop_ticks:
            self._drop_ticks[time] = []
            # Collect ends, starts and due monitors before routing sees a change.
            StageEvent(
                self.sim.env,
                core.NORMAL + 1,
                time - self.sim.env.now,
                lambda _: self._apply_drops(time),
                -1,
                time,
                0,
            )
        return self._drop_ticks[time]

    def _drop_targets(self, causes: Iterable[Target]) -> set[Target]:
        return {target for cause in causes for target in self._drop_facts[cause][1]}

    def gate_state(
        self,
    ) -> tuple[tuple[Entity, ...], tuple[Target, ...], tuple[Drain, ...]]:
        """Return the active down targets, drop targets and drains for admission."""
        drains = {drain for group in self._active_drains.values() for drain in group}
        drains.update(Drain(target) for target in self._drop_targets(self._mitigated))
        return (
            tuple(sorted(self.counts)),
            tuple(sorted(self._drop_targets(self._drop_counts))),
            tuple(
                sorted(
                    drains, key=lambda drain: (drain.target, drain.action, drain.metric)
                )
            ),
        )

    def _mask(self, target: Target) -> tuple[Entity, int]:
        if len(target) == 3:
            _, link, sender = target
            return ('link', link), 1 << (self.sim.network.link(link).edge(sender) % 2)
        return target, 3

    def _direction_masks(self, targets: Iterable[Target]) -> dict[Entity, int]:
        masks: dict[Entity, int] = {}
        for target in targets:
            key, mask = self._mask(target)
            masks[key] = masks.get(key, 0) | mask
        return masks

    def _effective(
        self,
        drops: Iterable[Target],
        mitigations: Iterable[Target],
        active: Mapping[object, tuple[Drain, ...]],
    ) -> dict[Entity, _Effect]:
        drains = {drain for group in active.values() for drain in group}
        dropped = self._direction_masks(self._drop_targets(drops))
        last_resort: dict[Entity, int] = {}
        increments: dict[Entity, list[int]] = {}
        hard = self._direction_masks(
            self._drop_targets(mitigations)
            | {d.target for d in drains if d.action == 'exclude'}
        )
        for drain in drains:
            if drain.action == 'exclude':
                continue
            key, mask = self._mask(drain.target)
            mask &= ~hard.get(key, 0)
            if not mask:
                continue
            if drain.action == 'last_resort':
                last_resort[key] = last_resort.get(key, 0) | mask
            else:
                metrics = increments.setdefault(key, [0, 0])
                for direction in (0, 1):
                    if mask & (1 << direction):
                        metrics[direction] = max(metrics[direction], drain.metric)
        return {
            key: _Effect(
                dropped.get(key, 0),
                hard.get(key, 0),
                last_resort.get(key, 0),
                (increments[key][0], increments[key][1])
                if key in increments
                else (0, 0),
            )
            for key in dropped.keys()
            | hard.keys()
            | last_resort.keys()
            | increments.keys()
        }

    def _publish_effects(self, effects: dict[Entity, _Effect]) -> None:
        old = self._effects
        if old == effects:
            return
        net = self.sim.network
        before = net.state
        try:
            with net.batch():
                for kind, name in sorted(old.keys() | effects.keys()):
                    key = kind, name
                    effect = effects.get(key, _Effect(0, 0, 0, (0, 0)))
                    if old.get(key) == effect:
                        continue
                    if kind == 'device':
                        net.device(name).configure(
                            dropped=bool(effect.dropped),
                            excluded=bool(effect.excluded),
                            last_resort=bool(effect.last_resort),
                            drain_metric=effect.metrics[0],
                        )
                    else:
                        net.link(name).configure(
                            dropped=effect.dropped,
                            excluded=effect.excluded,
                            last_resort=effect.last_resort,
                            drain_metrics=effect.metrics,
                        )
                self._effects = effects
        except BaseException:
            if net.state is before:
                self._effects = old
            raise

    def _normalize_drain(self, drain: Drain) -> tuple[Drain, ...]:
        return tuple(
            Drain(target, drain.action, drain.metric)
            for target in self._resolve_target(drain.target)
        )

    def _set_drains(self, changes: Mapping[object, tuple[Drain, ...]]) -> None:
        now = dict(self._active_drains)
        for token, drains in changes.items():
            if drains:
                now[token] = drains
            else:
                now.pop(token, None)
        effects = self._effective(self._drop_counts, self._mitigated, now)
        old_effects = self._effects
        try:
            self._publish_effects(effects)
        finally:
            if self._effects is not old_effects or effects == old_effects:
                self._active_drains = now

    def schedule_drains(self, events: Iterable[DrainEvent]) -> None:
        prepared = [(event, self._normalize_drain(event.drain)) for event in events]
        for event, _ in prepared:
            if event.start < self.sim.env.now:
                raise ValueError('cannot schedule a drain in the past')
        for event, drains in prepared:
            token = object()
            self._drain_tick(event.start)[token] = drains
            if event.duration is not None:
                self._drain_tick(event.start + event.duration)[token] = ()

    def _drain_tick(self, time: SimTime) -> dict[object, tuple[Drain, ...]]:
        if time not in self._drain_ticks:
            self._drain_ticks[time] = {}
            StageEvent(
                self.sim.env,
                core.NORMAL + 2,
                time - self.sim.env.now,
                lambda _: self._set_drains(self._drain_ticks.pop(time)),
                -1,
                time,
                0,
            )
        return self._drain_ticks[time]

    def _apply_drops(self, time: SimTime) -> None:
        ending_and_starting = self._drop_ticks.pop(time)
        starts = self._drop_starts.pop(time, 0)
        due = self._drop_due.pop(time, set())
        previous = self._drop_counts
        previous_mitigation = self._mitigated
        counts = previous.copy()
        for entity, delta in ending_and_starting:
            counts[entity] += delta
        counts = +counts
        since = {entity: self._drop_since.get(entity, time) for entity in counts}
        mitigation = previous_mitigation.intersection(counts)
        future = []
        for entity in counts.keys() - previous.keys():
            delay = self._drop_facts[entity][0]
            if delay == 0:
                mitigation.add(entity)
            elif not isinstance(delay, str):
                future.append((time + delay, entity))
        for entity in due.intersection(counts):
            delay = self._drop_facts[entity][0]
            if not isinstance(delay, str) and since[entity] + delay == time:
                mitigation.add(entity)
        effects = self._effective(counts, mitigation, self._active_drains)
        old_effects = self._effects
        try:
            self._publish_effects(effects)
        finally:
            if self._effects is not old_effects or effects == old_effects:
                self.fault_events += starts
                self._drop_counts, self._drop_since, self._mitigated = (
                    counts,
                    since,
                    mitigation,
                )
                for deadline, entity in future:
                    self._drop_tick(deadline)
                    self._drop_due.setdefault(deadline, set()).add(entity)

    def _start(self, event: FaultEvent) -> None:
        token = self._next
        try:
            self.acquire(entity for entity in event.entities if len(entity) == 2)
        finally:
            # A post-commit observer exception still leaves a real fault. Arm its
            # repair before propagating the exception; an aborted fault has none.
            if token in self._leases:
                self.fault_events += 1
                if event.duration is not None:
                    self.sim.at(
                        event.start + event.duration, lambda: self.release(token)
                    )


class Schedule:
    """Explicit ``FaultEvent`` objects."""

    def __init__(
        self,
        events: Iterable[FaultEvent],
        *,
        mitigation_time: Mapping[Target, float | str] | None = None,
        drain: Mapping[Target, str] | None = None,
    ) -> None:
        self.events = tuple(events)
        for i, event in enumerate(self.events):
            if not isinstance(event, FaultEvent):
                raise ValueError(f'events[{i}]: expected a FaultEvent, got {event!r}')
        self.mitigation_time = dict(mitigation_time or {})
        self.drain = dict(drain or {})

    def __iter__(self) -> Iterator[FaultEvent]:
        return iter(self.events)


class Draws:
    """A replayable sequence of failure sets (deduplication is Study's job)."""

    def __init__(self, draws: Iterable[FailureSet]) -> None:
        self.draws = tuple(draws)

    def __iter__(self) -> Iterator[FailureSet]:
        return iter(self.draws)

    @classmethod
    def enumerate(
        cls,
        network: Network,
        scope: str = 'links',
        k: int = 1,
        *,
        risk_groups: Mapping[str, Iterable[Entity]] | None = None,
    ) -> Draws:
        if k < 1:
            raise ValueError('k must be >= 1')
        if scope == 'links':
            names = sorted(network.state.links)
            return cls(
                FailureSet(excluded_links=tuple(c)) for c in combinations(names, k)
            )
        if scope == 'devices':
            return cls(
                FailureSet(tuple(c))
                for c in combinations(sorted(network.state.devices), k)
            )
        if scope == 'risk_groups':
            groups = resolve_groups(
                risk_groups
                if risk_groups is not None
                else getattr(network, 'netlab_sim_risk_groups', {})
            )
            return cls(
                FailureSet(risk_groups=tuple(c)).resolve(groups)
                for c in combinations(sorted(groups), k)
            )
        raise ValueError('scope must be links, devices or risk_groups')


@dataclass(frozen=True, slots=True)
class Distribution:
    """A distribution parameterized by its arithmetic mean, in seconds.

    Lognormal uses log-space ``sigma``; Weibull uses ``shape``. Scale/mu
    are calculated to preserve the supplied mean as the actual mean.
    """

    mean: float
    kind: str = 'exponential'
    sigma: float = 1.0
    shape: float = 1.0

    def __post_init__(self) -> None:
        _nonnegative(self.mean, 'mean')
        _nonnegative(self.sigma, 'sigma')
        if not math.isfinite(self.shape) or self.shape <= 0:
            raise ValueError('shape must be finite and > 0')
        if self.kind not in _PARAMETERS:
            raise ValueError(f'unknown distribution: {self.kind}')

    def sample(self, rng: random.Random) -> float:
        if self.mean == 0 or self.kind == 'constant':
            return self.mean
        if self.kind == 'exponential':
            value = rng.expovariate(1 / self.mean)
        elif self.kind == 'lognormal':
            value = rng.lognormvariate(
                math.log(self.mean) - self.sigma**2 / 2, self.sigma
            )
        else:
            scale = self.mean / math.gamma(1 + 1 / self.shape)
            value = rng.weibullvariate(scale, self.shape)
        _nonnegative(value, 'sample')
        return value


# Each distribution and the one parameter it needs besides its mean.
_PARAMETERS = {
    'exponential': None,
    'constant': None,
    'lognormal': 'sigma',
    'weibull': 'shape',
}
_DURATION_KEYS = frozenset({'mean', 'distribution', 'sigma', 'shape'})


def _number(value: object, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, Fraction)):
        raise ValueError(f'{where}: expected a number, got {value!r}')
    return float(value)


def _duration(entity: Entity, key: str, raw: object) -> Distribution:
    """One duration: its mean and distribution, with the parameter that needs."""
    where = f'{entity}: {key}'
    if not isinstance(raw, Mapping):
        raise ValueError(f'{where}: expected a mapping with mean and distribution')
    for setting in sorted(set(raw) - _DURATION_KEYS, key=str):
        raise ValueError(f'{where}: unknown setting {setting!r}')
    if 'mean' not in raw:
        raise ValueError(f'{where}: write mean')
    family = raw.get('distribution', 'exponential')
    if not isinstance(family, str):
        raise ValueError(f'{where}: distribution must be a name, got {family!r}')
    if family not in _PARAMETERS:
        raise ValueError(f'{where}: unknown distribution {family!r}')
    options = {}
    for parameter in ('sigma', 'shape'):
        owner = next(name for name, needs in _PARAMETERS.items() if needs == parameter)
        if family == owner:
            if parameter not in raw:
                raise ValueError(f'{where}: write {parameter} for {family}')
            options[parameter] = _number(raw[parameter], f'{where}.{parameter}')
        elif parameter in raw:
            raise ValueError(f'{where}: {parameter} is only for {owner}, not {family}')
    try:
        return Distribution(_number(raw['mean'], f'{where}.mean'), family, **options)
    except ValueError as error:
        raise ValueError(f'{where}: {error}') from None


_RENEWAL_KEYS = frozenset({'time_to_failure', 'time_to_repair'})


class Process:
    """Per-entity failure and repair renewal.

    ``Process({('link', name): {'time_to_failure': {'mean': 100},
    'time_to_repair': {'mean': 2, 'distribution': 'constant'}}}, seed=42)``
    starts healthy and draws the next failure again after each repair. Each
    duration has one mean, in seconds, and one distribution (exponential
    unless written); lognormal needs ``sigma`` and Weibull ``shape``.
    """

    def __init__(
        self, entities: Mapping[Entity, Mapping[str, Any]], *, seed: int = 0
    ) -> None:
        self.seed = seed
        self.parameters: dict[Entity, tuple[Distribution, Distribution]] = {}
        for entity in _entities(entities):
            params = entities[entity]
            if not isinstance(params, Mapping):
                raise ValueError(
                    f'{entity}: expected time_to_failure and time_to_repair'
                )
            for key in sorted(set(params) - _RENEWAL_KEYS, key=str):
                raise ValueError(f'{entity}: unknown setting {key!r}')
            for key in sorted(_RENEWAL_KEYS - set(params)):
                raise ValueError(f'{entity}: write {key}')
            ttf = _duration(entity, 'time_to_failure', params['time_to_failure'])
            ttr = _duration(entity, 'time_to_repair', params['time_to_repair'])
            if ttf.mean <= 0:
                raise ValueError(f'{entity}: time_to_failure: mean must be > 0')
            self.parameters[entity] = ttf, ttr

    def events(self, horizon: float) -> tuple[FaultEvent, ...]:
        _nonnegative(horizon, 'horizon')
        out = []
        for entity, (ttf, ttr) in self.parameters.items():
            rng = random.Random(derive_seed(self.seed, *entity))
            now = 0.0
            while now < horizon:
                start = now + ttf.sample(rng)
                if start >= horizon:
                    break
                duration = ttr.sample(rng)
                if start + duration <= now:
                    raise ValueError('renewal distribution failed to advance time')
                out.append(FaultEvent((entity,), start, duration))
                now = start + duration
        return tuple(sorted(out, key=lambda e: (e.start, e.entities)))
