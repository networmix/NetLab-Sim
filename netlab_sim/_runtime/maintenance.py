"""Execute resolved maintenance on the simulation clock."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from fractions import Fraction
from itertools import combinations
from typing import Any, Literal

from netlab_sim import _core as core
from netlab_sim._core import SimTime
from netlab_sim._runtime.failures import Drain, LeaseRegistry, Target, _nonnegative
from netlab_sim._runtime.pipeline import StageEvent
from netlab_sim._runtime.timeline import origin_from

RankValue = str | int | float | Fraction
WorkId = tuple[str, str]


@dataclass(frozen=True, slots=True)
class Work:
    name: str
    drain: Drain
    duration: float
    order: tuple[RankValue, ...] | None = None
    groups: tuple[tuple[str, RankValue], ...] = ()

    def __post_init__(self) -> None:
        _nonnegative(self.duration, 'duration')
        if self.duration == 0:
            raise ValueError(f'work {self.name!r} must have positive duration')


@dataclass(frozen=True, slots=True)
class Limit:
    group_by: str
    per_group: int


@dataclass(frozen=True, slots=True)
class Plan:
    name: str
    works: tuple[Work, ...]
    windows: tuple[tuple[float, float], ...] | None = None
    limits: tuple[Limit, ...] = ()
    gate: str | None = None


@dataclass(frozen=True, slots=True)
class GateRequest:
    gate: str
    time: SimTime
    down: tuple[Target, ...]
    dropped: tuple[Target, ...]
    drains: tuple[Drain, ...]
    admitted: tuple[WorkId, ...]
    candidate: WorkId | None
    candidate_effect: tuple[Drain, ...]


@dataclass(frozen=True, slots=True)
class GateVerdict:
    status: Literal['held', 'violated', 'refused']
    reason: str | None = None
    violating_cases: tuple[Any, ...] = ()


Gate = Callable[[GateRequest], GateVerdict]


class GateRefused(RuntimeError):
    def __init__(self, gate: str, verdict: GateVerdict):
        self.details = {
            'gate': gate,
            'reason': verdict.reason,
            'cases': list(verdict.violating_cases),
        }
        super().__init__(f'gate {gate!r} refused: {verdict.reason}')


def _rank_key(rank: tuple[RankValue, ...] | None) -> tuple[tuple[int, RankValue], ...]:
    result: list[tuple[int, RankValue]] = []
    for value in rank or ():
        if isinstance(value, bool):
            result.append((0, value))
        elif (
            isinstance(value, (int, Fraction))
            or isinstance(value, float)
            and math.isfinite(value)
        ):
            result.append((1, value))
        elif isinstance(value, str):
            result.append((2, value))
        else:
            raise ValueError(f'invalid rank value: {value!r}')
    return tuple(result)


def _check_ranks(left: WorkId, right: WorkId, ranks: Mapping[WorkId, tuple]) -> None:
    a, b = ranks[left], ranks[right]
    if not a or not b:
        issue = 'missing'
    else:
        for (ka, va), (kb, vb) in zip(a, b, strict=False):
            if ka != kb:
                break
            if va != vb:
                return
        issue = 'tied' if a == b else 'incomparable'
    raise ValueError(f'{issue} ranks for competing works {left!r} and {right!r}')


def plans_by_name(plans: Iterable[Plan]) -> dict[str, Plan]:
    found = {}
    for plan in plans:
        if plan.name in found:
            raise ValueError(f'duplicate maintenance plan: {plan.name!r}')
        if len({work.name for work in plan.works}) != len(plan.works):
            raise ValueError(f'duplicate work in plan {plan.name!r}')
        found[plan.name] = plan
    return found


@dataclass(frozen=True, slots=True)
class WorkSlot:
    duration: SimTime
    windows: tuple[tuple[SimTime, SimTime], ...] | None
    groups: tuple[tuple[str, RankValue, int], ...]


LimitBucket = tuple[str, tuple[str, RankValue, int]]


class PlanAdmission:
    """Track work lifetimes and decide starts in a caller-supplied order."""

    def __init__(self, slots: dict[WorkId, WorkSlot], order: Iterable[WorkId]):
        self.slots = slots
        self.order = tuple(order)
        self.pending = set(slots)
        self.running: dict[WorkId, SimTime] = {}
        self.last_wait: dict[WorkId, tuple[str, Any]] = {}
        sizes = Counter(
            (key[0], group) for key, slot in slots.items() for group in slot.groups
        )
        self.competition: dict[WorkId, tuple[LimitBucket, ...]] = {
            key: tuple(
                (key[0], group)
                for group in slot.groups
                if sizes[key[0], group] > group[2]
            )
            for key, slot in slots.items()
        }

    def status_at(
        self, key: WorkId, end: SimTime
    ) -> Literal['never_started', 'running', 'complete']:
        if key in self.pending:
            return 'never_started'
        return 'running' if self.running.get(key, end) > end else 'complete'

    def end(self, time: SimTime) -> list[WorkId]:
        ended = sorted(key for key, end in self.running.items() if end == time)
        for key in ended:
            del self.running[key]
        return ended

    def start(
        self,
        time: SimTime,
        check: Callable[[WorkId | None], object],
        started: Callable[[WorkId, SimTime], None],
        waited: Callable[[WorkId, str, Any, bool], None],
    ) -> None:
        def wait(key: WorkId, reason: str, details: Any = None) -> None:
            visible = self.last_wait.get(key) != (reason, details)
            waited(key, reason, details, visible)
            if visible:
                self.last_wait[key] = reason, details

        broken = check(None)
        for key in self.order:
            if key not in self.pending:
                continue
            slot = self.slots[key]
            end = time + slot.duration
            if end == float('inf') or end <= time:
                raise ValueError(f'duration for {key!r} must advance the finite clock')
            if slot.windows is not None and not any(
                a <= time and end <= b for a, b in slot.windows
            ):
                wait(key, 'windows')
                continue
            limited = next(
                (
                    group
                    for group in slot.groups
                    if sum(
                        k[0] == key[0] and group in self.slots[k].groups
                        for k in self.running
                    )
                    >= group[2]
                ),
                None,
            )
            if limited is not None:
                wait(key, 'limits', {'group_by': limited[0], 'value': limited[1]})
                continue
            rejected = broken or check(key)
            if rejected:
                wait(key, 'gate', rejected)
                continue
            started(key, end)
            self.pending.remove(key)
            self.running[key] = end


class Maintenance:
    """Apply plan effects before routing work and keep per-work outcomes."""

    def __init__(
        self,
        registry: LeaseRegistry,
        plans: Iterable[Plan],
        horizon: float,
        gate: Gate | None = None,
    ) -> None:
        self.registry = registry
        self.plans = plans_by_name(plans)
        self.horizon = horizon
        self.gate = gate
        self.works = {(p.name, w.name): w for p in self.plans.values() for w in p.works}
        self.effects = {
            key: registry._normalize_drain(w.drain) for key, w in self.works.items()
        }
        self.groups: dict[WorkId, tuple[tuple[str, RankValue, int], ...]] = {}
        self.rows: list[dict[str, Any]] = []
        self.outcomes: dict[WorkId, dict[str, Any]] = {
            key: {'start': None, 'end': None, 'first_wait': None} for key in self.works
        }
        self._ticks: set[SimTime] = set()
        self._evaluating = False
        opening = set()
        gated = any(p.gate is not None for p in self.plans.values())
        if gated and gate is None:
            raise ValueError('maintenance gates require a callback')
        for plan in self.plans.values():
            for start, end in plan.windows or ():
                _nonnegative(start, 'window start')
                _nonnegative(end, 'window end')
                if end <= start:
                    raise ValueError(f'empty window in plan {plan.name!r}')
                opening.add(start)
            for limit in plan.limits:
                if (
                    isinstance(limit.per_group, bool)
                    or not isinstance(limit.per_group, int)
                    or limit.per_group < 1
                ):
                    raise ValueError(
                        f'invalid per_group for {plan.name!r}.{limit.group_by}'
                    )
            for work in plan.works:
                values = dict(work.groups)
                groups = []
                for limit in plan.limits:
                    if limit.group_by not in values:
                        raise ValueError(
                            f'missing group {limit.group_by!r} for {plan.name!r}.{work.name}'
                        )
                    groups.append(
                        (limit.group_by, values[limit.group_by], limit.per_group)
                    )
                self.groups[(plan.name, work.name)] = tuple(groups)
        ranks = {key: _rank_key(w.order) for key, w in self.works.items()}
        self.admission = PlanAdmission(
            {
                key: WorkSlot(
                    work.duration, self.plans[key[0]].windows, self.groups[key]
                )
                for key, work in self.works.items()
            },
            sorted(self.works, key=lambda key: (ranks[key], key)),
        )
        for left, right in combinations(sorted(self.works), 2):
            if gated or any(
                group in self.admission.competition[right]
                for group in self.admission.competition[left]
            ):
                _check_ranks(left, right, ranks)
        if self.works:
            registry.sim.network.on_delta.append(self._changed)
            self._schedule(registry.sim.env.now)
            for time in sorted(opening):
                if time >= registry.sim.env.now:
                    self._schedule(time)

    def _changed(self, time: SimTime, origin: Any, delta: Any) -> None:
        if (
            not self._evaluating
            and (self.admission.pending or self.admission.running)
            and origin_from(origin)[0].kind == 'op'
        ):
            self._schedule(time)

    def _schedule(self, time: SimTime) -> None:
        if time >= self.horizon or time in self._ticks:
            return
        self._ticks.add(time)
        env = self.registry.sim.env
        StageEvent(
            env,
            core.NORMAL + 3,
            time - env.now,
            lambda _: self._advance(time),
            -1,
            time,
            0,
        )

    def _event(
        self, time: SimTime, key: WorkId, event: str, **fields: Any
    ) -> dict[str, Any]:
        row = dict(time=time, plan=key[0], work=key[1], event=event, **fields)
        self.rows.append(row)
        return row

    def _wait(
        self, time: SimTime, key: WorkId, reason: str, details: Any = None
    ) -> None:
        row = self._event(time, key, 'wait', reason=reason, details=details)
        if self.outcomes[key]['first_wait'] is None:
            self.outcomes[key]['first_wait'] = row

    def _gates(
        self, time: SimTime, candidate: WorkId | None = None
    ) -> list[dict[str, Any]]:
        names = {self.plans[key[0]].gate for key in self.admission.running}
        if candidate is not None:
            names.add(self.plans[candidate[0]].gate)
        if names <= {None}:
            return []
        assert self.gate is not None
        down, dropped, drains = self.registry.gate_state()
        rejected = []
        for name in sorted(name for name in names if name is not None):
            verdict = self.gate(
                GateRequest(
                    name,
                    time,
                    down,
                    dropped,
                    drains,
                    tuple(sorted(self.admission.running)),
                    candidate,
                    self.effects[candidate] if candidate is not None else (),
                )
            )
            if not isinstance(verdict, GateVerdict) or verdict.status not in (
                'held',
                'violated',
                'refused',
            ):
                raise ValueError(f'gate {name!r} must return a GateVerdict')
            if verdict.status == 'refused':
                raise GateRefused(name, verdict)
            if verdict.status == 'violated':
                rejected.append(
                    {
                        'gate': name,
                        'cases': list(verdict.violating_cases),
                        'reason': verdict.reason,
                    }
                )
        return rejected

    def _advance(self, time: SimTime) -> None:
        self._ticks.remove(time)
        self._evaluating = True
        try:
            self._admit(time)
        finally:
            self._evaluating = False

    def _admit(self, time: SimTime) -> None:
        ended = self.admission.end(time)
        if ended:
            self.registry._set_drains({key: () for key in ended})
            for key in ended:
                self.outcomes[key]['end'] = time
                self._event(time, key, 'end')

        def started(key: WorkId, end: SimTime) -> None:
            self.registry._set_drains({key: self.effects[key]})
            self.outcomes[key]['start'] = time
            self._event(time, key, 'start')
            self._schedule(end)

        def waited(key: WorkId, reason: str, details: Any, visible: bool) -> None:
            if visible:
                self._wait(time, key, reason, details)

        self.admission.start(time, lambda key: self._gates(time, key), started, waited)

    def result(self, end: SimTime) -> dict[str, Any]:
        at_horizon = end == self.horizon
        rows = [row for row in self.rows if row['time'] < end]
        works = []
        for key, outcome in sorted(self.outcomes.items()):
            start, first_wait = outcome['start'], outcome['first_wait']
            if start is not None and start >= end:
                start = None
            if first_wait is not None and first_wait['time'] >= end:
                first_wait = None
            status = (
                'never_started' if start is None else self.admission.status_at(key, end)
            )
            work: dict[str, Any] = dict(
                plan=key[0],
                work=key[1],
                status=status,
                start=start,
                end=None,
                first_wait=first_wait,
            )
            if status == 'complete':
                work['end'] = self.admission.running.get(key, outcome['end'])
            elif at_horizon:
                rows.append(dict(time=end, plan=key[0], work=key[1], event=status))
            works.append(work)
        complete = all(work['status'] == 'complete' for work in works)
        done = max((w['end'] for w in works), default=0) if complete else None
        return {'events': rows, 'works': works, 'completed_at': done}
