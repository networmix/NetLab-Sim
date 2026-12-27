"""Advance bound maintenance and group health on the same model clock.

The forecast of a gate uses the same phases, health clocks and limits as the
live calendar. It can finish an installation and thereby end a fault that
depends on the old value, and it includes announced outages. It neither draws
future faults nor starts other tasks.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from copy import copy
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import cast

import netlab_model as nm  # pyright: ignore[reportMissingImports]

from netlab_sim._admission import Contention, Ticket, admit, opening
from netlab_sim._campaigns import Campaigns, releases
from netlab_sim._health import HealthClock


@dataclass(frozen=True, slots=True)
class GateRequest:
    """The states of the network in which a gate has to check its questions.

    Times are offsets from the start of the run in the model's time unit.
    """

    questions: tuple[str, ...]
    """The names of the static questions to ask in every state."""
    time: Fraction
    """When the check takes place."""
    case: nm.EffectiveTimeCase
    """The state at that time, before the change that is being checked."""
    admitted: tuple[nm.TimedTask, ...]
    """The tasks that have already started at this instant."""
    candidate: nm.TimedTask | None
    """The task that asks to start or to shut its target down, or None when
    running work is checked again after a change."""
    states: tuple[tuple[Fraction, nm.EffectiveTimeCase], ...]
    """The projected states to check, each with the time at which it begins or
    at which the demand of a question changes in it."""


Gate = Callable[[GateRequest], nm.GateResult]


class CallbackError(Exception):
    """An error of the caller's gate, wrapped so that it is not taken for a
    stop of the run or a refusal of the adapter.
    """

    def __init__(self, original: Exception) -> None:
        self.original = original


class GateStopped(RuntimeError):
    def __init__(self, reason: Mapping[str, nm.RecordValue]) -> None:
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Action:
    instant: Fraction
    kind: str
    identity: tuple
    phase: int | None = None
    reason: nm.RecordValue | None = None
    breaches: tuple[dict[str, nm.RecordValue], ...] = ()
    details: dict | None = None


@dataclass(frozen=True, slots=True)
class _Running:
    start: Fraction
    phase: int
    committed: bool
    # Frozen at admission. Each entry sets a (target, field) to a value index.
    assignments: tuple[tuple[tuple[int, int], int], ...] = ()
    history: tuple[tuple[tuple[int, int], tuple[int, ...]], ...] = ()
    order: tuple = ()

    def phase_end(self, task: nm.TimedTask) -> Fraction:
        index = self.phase + 1
        return self.start + Fraction(
            task.phases[index].after if index < len(task.phases) else task.duration
        )


def _reading(breach: nm.Breach) -> dict[str, nm.RecordValue]:
    return dict(
        bound=breach.bound, index=breach.index, value=breach.value, limit=breach.limit
    )


def _copy_record(value: nm.RecordValue) -> nm.RecordValue:
    if isinstance(value, Mapping):
        return {key: _copy_record(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, str):
        return tuple(_copy_record(item) for item in value)
    return value


def _blocker(reason: nm.RecordValue) -> object:
    """The part of a reason that identifies a wait. Without the time of the
    violation, a later forecast of the same one continues the wait.
    """
    if isinstance(reason, Mapping):
        if reason.get('kind') == 'gate' and 'checks' in reason:
            return tuple(
                {k: v for k, v in check.items() if k != 'at'}
                for check in cast(nm.GateResult, reason['checks'])
            )
        if reason.get('kind') == 'health':
            return {k: v for k, v in reason.items() if k != 'at'}
    return reason


def _different_drains(left: nm.EffectiveTimeCase, right: nm.EffectiveTimeCase) -> bool:
    """Whether the drains differ on targets that are available in both
    forecasts.
    """
    a, b = left.drains, right.drains
    if replace(a, tasks=b.tasks) == b:
        return False
    nodes = set(left.failures.nodes) | set(right.failures.nodes)
    links = set(left.failures.links) | set(right.failures.links)
    edges = set(left.failures.edges) | set(right.failures.edges)
    if not (nodes or links or edges):
        return True

    # Metrics and path prepends are derived from these resolved targets.
    def acting(targets: nm.ActionTargets):
        return (
            tuple(i for i in targets.nodes if i not in nodes),
            tuple(i for i in targets.links if i not in links),
            tuple(
                e
                for e in targets.edges
                if e not in edges and e[0] not in links and e[1] not in nodes
            ),
        )

    return any(
        acting(x) != acting(y)
        for x, y in (
            (a.exclude, b.exclude),
            (a.last_resort, b.last_resort),
            (a.soft, b.soft),
        )
    )


class Operations:
    """The first keys index health groups. The rest identify individual jobs."""

    def __init__(
        self,
        time: nm.TimeRequest,
        resolver: nm.TimeCaseResolver,
        alone: tuple | None,
        gate: Gate | None,
        emit: Callable[[Action], None],
        campaigns: Campaigns | None = None,
    ):
        self.time = time
        self.resolver = resolver
        self.alone = alone is not None
        self.gate = gate
        self.next_gate_change: (
            Callable[[tuple[str, ...], Fraction], nm.Number | None] | None
        ) = None
        self.values: dict[tuple[int, int], int] = {}
        self.emit = emit
        self.history: dict[int, list[Action]] = {}
        self.now = Fraction(0)
        self.active: tuple[nm.TimedFault, ...] = ()
        self.clocks = [HealthClock() for _ in time.groups]
        self.plans: dict[int, nm.TimedPlan] = {}
        self.tasks: dict[int, nm.TimedTask] = {}
        for plan in time.maintenance:
            for task in plan.tasks:
                if alone is None or task.identity == alone:
                    key = len(self.clocks) + len(self.tasks)
                    self.tasks[key] = task
                    self.plans[key] = plan
        self.campaigns = campaigns
        self.capacity_field: int | None = None
        if campaigns is not None:
            self.capacity_field = next(
                (i for i, field in enumerate(time.fields) if field.name == 'capacity'),
                None,
            )
        self.observed: tuple[nm.TimedFault, ...] = ()
        self.announced: tuple[nm.TimedFault, ...] = ()
        # Equal faults may have different lifetimes. Follow the instance
        # through projection so only a matching replacement releases it.
        self.matches: dict[int, nm.ValueFault] = {}
        self.pairs: dict[int, tuple[int, int]] = {}
        if campaigns is not None:
            self.values.update(campaigns.initial)
            ids = {p.name: i for i, p in enumerate(time.maintenance)}
            for k, task in self.tasks.items():
                if self.plans[k].campaign:
                    assert task.target is not None
                    self.pairs[k] = ids[self.plans[k].name], task.target
        self.pending = set(self.tasks)
        self.pending.difference_update(self.pairs)
        self.recovering: set[int] = set()
        self.running: dict[int, _Running] = {}
        self.ready: dict[int, Fraction] = {}
        if campaigns is not None:
            origins = {}
            for spec in campaigns.specs:
                for stage in spec.stages:
                    for via in (stage, stage.rollback):
                        if via is not None:
                            for p in via.plans:
                                if p is not None:
                                    origins.setdefault(p, Fraction(spec.start))
            for k, (p, _) in self.pairs.items():
                if p in origins:
                    first = self._opening(k, origins[p])
                    if first is not None:
                        self.ready[k] = first
        self.last_wait: dict[int, nm.RecordValue] = {}
        self.rejected: dict[int, tuple[tuple, nm.RecordValue]] = {}
        self.wake: Fraction | None = None
        self.forecast = False
        self.changed = False
        self.blocked: nm.RecordValue | None = None

    def identity(self, key: int) -> tuple:
        return (
            self.tasks[key].identity
            if key in self.tasks
            else self.time.groups[key].identity
        )

    def _record(
        self,
        key: int,
        kind: str,
        *,
        phase: int | None = None,
        reason: nm.RecordValue | None = None,
        breaches=(),
        assignments=(),
    ) -> None:
        if not self.forecast:
            details: dict[str, nm.RecordValue] | None = None
            if assignments:
                fields = self.time.fields
                details = {
                    'set': {
                        fields[f].name: fields[f].forms[v] for (_, f), v in assignments
                    }
                }
                if kind == 'task_start':
                    assert self.campaigns is not None
                    details['campaigns'] = tuple(
                        self.campaigns.specs[i].name
                        for i in sorted(self.campaigns.requesters[self.pairs[key]])
                    )
            event = Action(
                self.now, kind, self.identity(key), phase, reason, breaches, details
            )
            observation = kind in ('task_wait', 'health_wait', 'task_withdrawn')
            if not observation or key in self.pairs:
                self.history.setdefault(key, []).append(event)
            if not observation:
                self.rejected.clear()
                if self.blocked and kind in (
                    'health_end',
                    'health_phase',
                    'task_phase',
                ):
                    self.changed = True
            self.emit(event)

    def _schedule(self, instant: Fraction) -> None:
        if instant > self.now and (self.wake is None or instant < self.wake):
            self.wake = instant

    def _work(self, exclude: frozenset[int] = frozenset()):
        return tuple(
            (self.tasks[k], r.phase)
            for k, r in self.running.items()
            if k not in exclude
        )

    def _drains(self, exclude: frozenset[int] = frozenset()):
        return tuple(
            (self.time.groups[i], c.phase)
            for i, c in enumerate(self.clocks)
            if c.started is not None and i not in exclude
        )

    def _capacities(self) -> tuple[tuple[int, nm.Number], ...]:
        index = self.capacity_field
        if index is None:
            return ()
        field = self.time.fields[index]
        return tuple(
            (self.time.targets[t].row, cast(nm.Number, field.values[value]))
            for (t, f), value in self.values.items()
            if f == index and value != field.initial[t]
        )

    def _capacity_changes(self) -> dict[int, tuple[Fraction, bool]]:
        """For each running task that installs a capacity, when it does and
        whether the rate is lower from then on.
        """
        index = self.capacity_field
        if index is None:
            return {}
        rates = self.time.fields[index].values
        changes = {}
        for k, job in self.running.items():
            for pair, value in job.assignments:
                if pair[1] == index and value != self.values[pair]:
                    changes[k] = (
                        job.start + Fraction(self.tasks[k].duration),
                        cast(nm.Number, rates[value])
                        < cast(nm.Number, rates[self.values[pair]]),
                    )
        return changes

    def case(self, exclude: frozenset[int] = frozenset()) -> nm.EffectiveTimeCase:
        return self.resolver.resolve(
            self.active,
            tasks=self._work(exclude),
            drains=self._drains(),
            capacities=self._capacities(),
        )

    def _health(self, *, before_admission: bool = False) -> bool:
        self.recovering = set()
        restored = False
        if not self.clocks:
            return False
        # A first phase can immediately replace the last cause of a
        # violation. Defer recording that recovery until admissions finish.
        can_replace = before_admission and any(
            self.tasks[k].phases and self.tasks[k].phases[0].down for k in self.pending
        )
        readings = self.resolver.broken(self.active, self._work())
        for i, (clock, broken) in enumerate(zip(self.clocks, readings, strict=True)):
            if (
                can_replace
                and not broken
                and (clock.broken or clock.recovered is not None)
            ):
                self.recovering.add(i)
                continue
            if bool(broken) != bool(clock.broken):
                restored |= not broken
                self._record(
                    i,
                    'health_broken' if broken else 'health_restored',
                    breaches=tuple(map(_reading, broken)),
                )
            clock.observe(self.now, tuple(range(len(broken))))
            if not broken:
                self.last_wait.pop(i, None)
        for i, c in enumerate(self.clocks):
            if (
                i not in self.recovering
                and c.recovered is not None
                and self._release_due(i)
            ):
                c.release()
                self._record(i, 'health_end')
                restored = True
        return restored

    def _release_due(self, i: int) -> bool:
        recovered = self.clocks[i].recovered
        start = self.now if recovered is None else recovered
        return start + self._policy(i).hold <= self.now

    def _policy(self, i: int):
        return self.time.health[self.time.groups[i].policy]

    def _deadline(self, i: int):
        clock, policy = self.clocks[i], self._policy(i)
        index = clock.phase + 1
        offset = policy.phases[index].after if index < len(policy.phases) else None
        return clock.deadline(policy.for_time, policy.hold, offset)

    def _reactions(self) -> list[Ticket]:
        tickets = []
        for i, clock in enumerate(self.clocks):
            policy = self._policy(i)
            phases = policy.phases
            if not phases or i in self.recovering:
                continue
            while True:
                due = self._deadline(i)
                if due is None:
                    break
                if due > self.now:
                    self._schedule(Fraction(due))
                    break
                if clock.started is None:
                    tickets.append(self._ticket(i, Fraction(due)))
                    break
                clock.phase += 1
                self._record(i, 'health_phase', phase=clock.phase)
        return tickets

    def _ticket(self, key: int, ready: Fraction) -> Ticket:
        rank = (self.tasks[key] if key in self.tasks else self.time.groups[key]).rank
        parts = []
        for part in rank:
            if part is None:
                break
            parts.append(part)
        run = self.running.get(key)
        order = run.order if run is not None else self._campaign_order(key)
        return Ticket(key, ready, tuple(parts), order)

    def _campaign_order(self, key: int) -> tuple:
        if key not in self.pairs:
            return ()
        assert self.campaigns is not None
        priority = self.campaigns.priority.get(self.pairs[key])
        if priority is None:
            return ()
        start, c, stage, position = priority
        if c is None:
            return start, -1, ()
        ordered = self.campaigns.specs[c].stages[stage].ordered
        return start, c, (stage, position) if ordered else ()

    def _opening(self, k: int, now: Fraction) -> Fraction | None:
        windows = self.plans[k].windows
        if windows is None:
            return now
        return min(
            (
                start
                for w in windows
                if (
                    start := opening(
                        now,
                        Fraction(self.tasks[k].duration),
                        Fraction(w.start),
                        Fraction(w.end),
                        None if w.period is None else Fraction(w.period),
                    )
                )
                is not None
            ),
            default=None,
        )

    def _jobs(self, returned: set[int]) -> list[Ticket]:
        tickets = []
        for k in sorted(
            self.pending, key=lambda k: nm.task_order(self.tasks[k].identity)[1:]
        ):
            if k in self.pairs and self.campaigns is not None:
                paused = self.campaigns.paused.get(self.pairs[k])
                if paused is not None:
                    self._wait(k, dict(kind='campaign', campaign=paused))
                    continue
            windows = self.plans[k].windows
            if windows is not None and not self.alone:
                at = self._opening(k, self.now)
                if at != self.now:
                    if at is not None:
                        self._schedule(at)
                    if k not in returned:
                        self._wait(k, {'kind': 'windows'})
                    continue
            if k not in returned:
                tickets.append(self._ticket(k, self.ready.setdefault(k, self.now)))
        return tickets

    def _limit(self, k: int) -> nm.RecordValue | None:
        if not self.time.limits or (self.alone and k in self.tasks):
            return None
        limits = (
            range(len(self.time.limits)) if k in self.tasks else self._policy(k).respect
        )
        if not limits:
            return None
        jobs, drains = self._work(), self._drains()
        if drains and self.recovering:
            # A release due now can free a place for a start, even while
            # the final health reading is pending. Include earlier winners.
            readings = self.resolver.broken(self.active, jobs)
            released = frozenset(
                i for i in self.recovering if not readings[i] and self._release_due(i)
            )
            drains = self._drains(released)
        usage = self.resolver.usage(self.active, jobs, drains)
        if k in self.tasks:
            jobs += ((self.tasks[k], 0),)
        else:
            drains += ((self.time.groups[k], 0),)
        proposed = self.resolver.usage(self.active, jobs, drains)
        for index in limits:
            limit = self.time.limits[index]
            if proposed[index] > max(limit.max_unavailable, usage[index]):
                return dict(
                    kind='limits',
                    domain=limit.domain,
                    of=limit.kind,
                    limit=limit.max_unavailable,
                    usage=usage[index],
                )
        return None

    def _replacing(self) -> tuple[nm.TimedFault, ...]:
        if not self.matches or self.campaigns is None:
            return ()
        future = self.values.copy()
        for patch in self.campaigns.patches.values():
            future.update(patch)
        return tuple(f for f in self.active if self._releases(f, future))

    def _releases(self, f, values):
        source = self.matches.get(id(f))
        return source is not None and releases(
            source, range(len(self.time.fields)), values
        )

    def _clears_drop(
        self, fault: nm.TimedFault, values: dict[tuple[int, int], int]
    ) -> bool:
        return self._releases(fault, values) and all(
            effect == 'drop' for effect, _ in fault.causes
        )

    def _repairs_drop(self, job: _Running) -> bool:
        if not self.matches or not job.assignments:
            return False
        installed = self.values | dict(job.assignments)
        return any(self._clears_drop(f, installed) for f in self.active)

    def _down(self, key: int, faults: tuple[nm.TimedFault, ...]) -> bool:
        """Whether faults alone keep the target of a task down. A target that
        only drops traffic does not count, since it still attracts traffic and
        the work changes that.
        """
        if not faults:
            return False
        down = tuple(
            f if len(causes) == len(f.causes) else replace(f, causes=causes)
            for f in faults
            if (causes := tuple(c for c in f.causes if c[0] == 'down'))
        )
        return bool(down) and self.resolver.failed(self.tasks[key], down)

    def _shutdowns(self) -> dict[int, nm.TimedFault]:
        """The running shutdowns as faults, used only to test whether other
        work keeps a target down.
        """
        shutdowns = {}
        for k, run in self.running.items():
            task = self.tasks[k]
            if task.phases and task.phases[run.phase].down and task.cause is not None:
                shutdowns[k] = nm.TimedFault(
                    run.start + Fraction(task.phases[run.phase].after),
                    run.phase_end(task),
                    (('down', task.cause),),
                    model=task.model,
                )
        return shutdowns

    def _stays_failed(self, key: int) -> bool:
        """Whether failures without an announced repair alone keep the target
        down.
        """
        if not self.active:
            return False
        active = self.active
        if self.announced:
            repairs = {id(f) for f in self.announced if f.end < self.time.horizon}
            active = tuple(f for f in active if id(f) not in repairs)
        return self._down(key, active)

    def _denied(self, k: int) -> nm.RecordValue | None:
        if k in self.pairs:
            _, target = self.pairs[k]
            if any(self.pairs[j][1] == target for j in self.running if j in self.pairs):
                return dict(kind='busy')
        if k in self.tasks:
            limit = self.plans[k].max_parallel
            if (
                limit is not None
                and sum(self.plans[j] is self.plans[k] for j in self.running) >= limit
            ):
                return dict(kind='parallel', plan=self.plans[k].name, limit=limit)
        reason = self._limit(k)
        if reason or k not in self.tasks or self.alone:
            return reason
        task = self.tasks[k]
        if task.bounds:
            unmet = self.resolver.unmet(
                task, self.active, self._work(), replacing=self._replacing()
            )
            if unmet:
                return dict(kind='require', **_reading(unmet[0]))
        if self._stays_failed(k):
            return None
        return self.blocked or self._audit(k)

    def _start(self, k: int) -> None:
        self.last_wait.pop(k, None)
        if k in self.tasks:
            self.pending.remove(k)
            task = self.tasks[k]
            assignments = ()
            history = ()
            if k in self.pairs:
                assert self.campaigns is not None
                assignments = self.campaigns.patches[self.pairs[k]]
                history = tuple(
                    (pair, self.campaigns.proposed[pair]) for pair, _ in assignments
                )
            down = bool(task.phases and task.phases[0].down)
            self.running[k] = _Running(
                self.now, 0, down, assignments, history, self._campaign_order(k)
            )
            self._record(k, 'task_start', assignments=assignments)
        else:
            self.clocks[k].start(self.now)
            self._record(k, 'health_phase', phase=0)

    def _wait(self, k: int, reason: nm.RecordValue) -> None:
        previous = self.last_wait.get(k)
        if previous == reason or (
            previous is not None and _blocker(previous) == _blocker(reason)
        ):
            return
        self.last_wait[k] = reason
        self._record(
            k, 'task_wait' if k in self.tasks else 'health_wait', reason=reason
        )

    def finish(self, instant: Fraction) -> None:
        self.now = instant
        installed = False
        for k, run in tuple(self.running.items()):
            if run.start + self.tasks[k].duration <= self.now:
                del self.running[k]
                if run.assignments:
                    self.values.update(run.assignments)
                    if not self.forecast and self.campaigns is not None:
                        self.campaigns.history.update(run.history)
                    installed = True
                self.changed = True
                self._record(k, 'task_end', assignments=run.assignments)
        if installed and self.forecast and self.matches:
            self.active = tuple(
                f for f in self.active if not self._releases(f, self.values)
            )

    def _advance_work(self) -> set[int]:
        review: set[int] = set()
        returned: set[int] = set()

        def move(k: int) -> None:
            run = self.running[k]
            index = run.phase + 1
            down = self.tasks[k].phases[index].down
            self.running[k] = replace(run, phase=index, committed=run.committed or down)
            self._record(k, 'task_phase', phase=index)
            review.discard(k)

        def cancel(k: int, reason: nm.RecordValue) -> None:
            del self.running[k]
            self.pending.add(k)
            returned.add(k)
            review.remove(k)
            self.last_wait[k] = reason
            self._record(k, 'task_return', reason=reason)

        def check(
            k: int, without: frozenset[int] = frozenset()
        ) -> nm.RecordValue | None:
            # At simultaneous shutdowns, only earlier winners can take
            # capacity away from the candidate. Keep the candidate's clock.
            if self._stays_failed(k):
                return None
            return self._audit(k, frozenset(review - {k}) | without)

        for k, run in tuple(self.running.items()):
            phases = self.tasks[k].phases
            index = run.phase + 1
            if index >= len(phases) or run.start + phases[index].after > self.now:
                continue
            if phases[index].down and not (
                run.committed or self.forecast or self.alone
            ):
                review.add(k)
            else:
                move(k)

        if review:
            tickets = [self._ticket(k, self.ready[k]) for k in sorted(review)]
            admit(tickets, check, move, cancel, without=check)
            self.changed |= bool(returned)
        return returned

    def _without(self, key: int, winners: frozenset[int]) -> nm.RecordValue | None:
        trial = copy(self)
        trial.rejected = {}
        trial.running = self.running.copy()
        trial.clocks = self.clocks.copy()
        for winner in winners:
            if winner in self.tasks:
                del trial.running[winner]
            else:
                clock = trial.clocks[winner] = copy(self.clocks[winner])
                clock.release()
        return trial._denied(key)

    def members(self, conflict: Contention) -> tuple[tuple, ...]:
        return tuple(self.identity(k) for k in conflict.keys)

    def _advance_campaigns(self) -> None:
        c = self.campaigns
        assert c is not None

        def emit(k, kind, **details):
            self.emit(
                Action(
                    self.now, 'campaign_' + kind, (c.specs[k].name,), details=details
                )
            )

        if self.active != self.observed:
            for k in tuple(self.running):
                if k not in self.pairs:
                    continue
                task = self.tasks[k]
                if self.resolver.failed(task, self.active) and not self.resolver.failed(
                    task, self.observed
                ):
                    del self.running[k]
                    self.changed = True
                    self._record(k, 'task_interrupt')
            self.observed = self.active
        delay = c.advance(
            self.now, self.values, self.resolver.broken(self.active, ()), emit
        )
        if delay is not None:
            self._schedule(delay)

    def _sync_campaign_jobs(self, campaigns: Campaigns) -> None:
        """Close a recorded wait only when its plan no longer has work on the target."""
        for k, pair in self.pairs.items():
            if k in self.running:
                continue
            if pair in campaigns.patches or pair in campaigns.paused:
                self.pending.add(k)
            else:
                self.pending.discard(k)
                if self.last_wait.pop(k, None) is not None:
                    self._record(k, 'task_withdrawn')

    def advance(
        self, now: Fraction, active: tuple[nm.TimedFault, ...]
    ) -> Fraction | None:
        if self.announced and not self.forecast:
            self.announced = tuple(f for f in self.announced if f.end > now)
        self.changed |= self.active != active
        self.now, self.active = now, active
        self.wake = None
        self.finish(now)
        if not self.forecast and self.campaigns is not None:
            self._advance_campaigns()
        returned = self._advance_work()
        if not self.forecast and self.campaigns is not None:
            self._sync_campaign_jobs(self.campaigns)
        self._health(before_admission=not self.forecast)
        queue = self._reactions()
        if not self.forecast:
            if not self.alone and (
                self.changed or self.blocked or self.next_gate_change is not None
            ):
                self.rejected.clear()
                self.blocked = self._audit(None) if self.running else None
            self.changed = False
            queue.extend(self._jobs(returned))
        first = True
        while queue or self.recovering:
            admit(
                queue,
                self._denied,
                self._start,
                self._wait if first else lambda *_: None,
                without=self._without,
                retry=True,
            )
            # A shutdown can immediately withdraw a whole group. A waiting
            # job on another member then takes no additional place. Keep
            # its original ticket and wait reason through all retries.
            restored = self._health()
            added = self._reactions()
            if added:
                admit(
                    added,
                    self._limit,
                    self._start,
                    self._wait,
                    without=self._without,
                    retry=True,
                )
                self._reactions()
            if not restored and not any(
                self.clocks[t.key].started is not None for t in added
            ):
                break
            # A final recovery can also clear a refusal. Retrying now
            # starts a fresh observation clock at this same instant.
            if restored and not self.forecast:
                self.rejected.clear()
                if self.blocked:
                    self.blocked = self._audit(None) if self.running else None
            queue = [t for t in queue if t.key in self.pending]
            first = False
        for k, run in self.running.items():
            self._schedule(run.phase_end(self.tasks[k]))
        return self.wake

    def _projection(self, horizon: Fraction) -> Operations:
        trial = copy(self)
        trial.forecast = True
        trial.values = self.values.copy()
        trial.running = self.running.copy()
        trial.pending = self.pending.copy()
        trial.last_wait = self.last_wait.copy()
        trial.clocks = [copy(c) for c in self.clocks]
        known = {id(f) for f in self.announced}
        trial.active = tuple(
            f if id(f) in known and f.end < horizon else replace(f, end=horizon)
            for f in self.active
        )
        trial.matches = {
            id(clone): self.matches[id(old)]
            for old, clone in zip(self.active, trial.active, strict=True)
            if id(old) in self.matches
        }
        return trial

    def _next_outage(self, after: Fraction) -> Fraction | None:
        return min(
            (
                Fraction(t)
                for f in self.announced
                for t in (f.start, f.end)
                if after < t < self.time.horizon
            ),
            default=None,
        )

    def _forecast_step(self, instant: Fraction) -> Fraction | None:
        """Advance work, health and announced outages on one projected clock."""
        active = self.active
        if self.announced and self.now < instant < self.time.horizon:
            active = tuple(f for f in active if f.end > instant)
            active += tuple(f for f in self.announced if f.start == instant)
        wake = self.advance(instant, active)
        if self.announced:
            edge = self._next_outage(instant)
            if edge is not None and (wake is None or edge < wake):
                return edge
        return wake

    def _follow(self, trial: Operations) -> None:
        """Advance this baseline to the time of the trial with the same inputs,
        including the end of a drop that the installation repairs, but without
        the work under review.
        """
        while self.wake is not None and self.wake < trial.now:
            self.wake = self._forecast_step(self.wake)
        # Releasing a matching drop can itself end a group withdrawal.
        # Let both clocks observe that repair at installation, while only
        # the trial sees the job's drains, shutdowns and new nominal rate.
        if self.matches:
            active = tuple(
                f for f in self.active if not self._clears_drop(f, trial.values)
            )
            if len(active) != len(self.active):
                self.active = active
                self.wake = trial.now
        if self.wake == trial.now:
            self.wake = self._forecast_step(trial.now)

    def _same_reactions(self, other: Operations) -> bool:
        # A released clock may retain its last phase number. Only the
        # active drains and their pending transitions can extend the check.
        if self._drains() != other._drains():
            return False
        for i, clock in enumerate(self.clocks):
            phases = self._policy(i).phases
            if phases and self._deadline(i) != other._deadline(i):
                return False
            # A new break can cancel a hold and resume escalation
            # relative to the original withdrawal.
            if (
                clock.phase + 1 < len(phases)
                and clock.started != other.clocks[i].started
            ):
                return False
        return True

    def _overrun(self, baseline: Operations, horizon: Fraction) -> Fraction | None:
        """The first health deadline beyond the horizon that exists only
        because of the work, or None.
        """
        deadlines = []
        for i in range(len(self.clocks)):
            if not self._policy(i).phases:
                continue
            due = self._deadline(i)
            if due is not None and due > horizon and due != baseline._deadline(i):
                deadlines.append(Fraction(due))
        return min(deadlines, default=None)

    def _touched(
        self, key: int, policies: Collection[int], others: tuple[int, ...]
    ) -> frozenset[int]:
        """The groups of the gate's policies in which the task takes a member
        that the other tasks have not taken.
        """
        return frozenset(
            i
            for i in self.resolver.touched(
                self.tasks[key], self.active, [(self.tasks[k], 0) for k in others]
            )
            if self.time.groups[i].policy in policies
        )

    def _boundary(self, questions: tuple[str, ...], after: Fraction) -> Fraction | None:
        assert self.next_gate_change is not None
        at = self.next_gate_change(questions, after)
        if at is None or at >= self.time.horizon:
            return None
        if at <= after:
            raise ValueError('gate boundaries must advance time')
        return Fraction(at)

    def _retry(
        self,
        key: int | None,
        moving: set[Fraction],
        names: tuple[str, ...],
        until: Fraction | None,
    ) -> None:
        if until is not None and key is not None and key in self.running:
            # At shutdown the rejected phase is due now. On a fresh
            # attempt it follows the full preparation again.
            until += self.now - self.running[key].start
        # A phase at offset Δ first sees the new state at start B - Δ.
        # A later phase cannot remove an earlier violation.
        for at in moving:
            if until is not None and at > until:
                continue
            if self.announced:
                edge = self._next_outage(at)
                if edge is not None:
                    self._schedule(self.now + (edge - at))
            if names and self.next_gate_change is not None:
                change = self._boundary(names, at)
                if change is not None:
                    self._schedule(self.now + (change - at))

    def _affects(
        self,
        key: int,
        baseline: Operations | None,
        exclude: frozenset[int],
    ) -> bool:
        """Whether the work still affects the network, apart from the rates
        that it has installed.
        """
        if key in self.running:
            task, run = self.tasks[key], self.running[key]
            # A live repair need not wait for the fault it clears.
            if not task.phases:
                return not self._repairs_drop(run)
            # A shutdown also changes the causes available to a gate's
            # extra cuts, even if a redundant rail hides the loss.
            if task.phases[run.phase].down:
                return True
        elif baseline is None or self._drains() == baseline._drains():
            return False
        # A drain may be masked by a stronger one. Compare resolved
        # actions without the list of jobs that requested them.
        without = baseline.case() if baseline is not None else self.case(exclude)
        return _different_drains(self.case(), without)

    def _questions(self, keys: set[int], reviewed: set[int]) -> tuple[str, ...]:
        if keys.isdisjoint(reviewed):
            return ()
        return tuple(
            sorted({q for k in keys for q in self.plans[k].gate}, key=nm.address_order)
        )

    def _audit(
        self, key: int | None, skip: frozenset[int] = frozenset()
    ) -> nm.RecordValue | None:
        works = self.running.keys() - skip
        policies: Collection[int] = ()
        watched: frozenset[int] = frozenset()
        others = False
        if key is not None:
            others = bool(works - {key})
            works.add(key)
            policies = self.plans[key].gate_policies
            if policies:
                watched = self._touched(key, policies, ())
        gated = {k for k in works if self.plans[k].gate}
        concerned = bool(gated or watched)
        if not concerned and not (policies and (others or self.announced)):
            return None

        horizon = Fraction(self.time.horizon)
        trial = self._projection(horizon)
        before = trial.case()
        for k in skip:
            del trial.running[k]
        if key is not None and key not in trial.running:
            trial._start(key)
        changes = trial._capacity_changes()
        reviewed = {key} if key is not None else works
        reduced = any(k in reviewed and lower for k, (_, lower) in changes.items())
        # Recheck running jobs together. At admission, compare without
        # the candidate and keep the questions of other affected jobs.
        tracked = gated | reviewed
        excluded = {k: frozenset(reviewed if key is None else {k}) for k in tracked}
        baselines: dict[frozenset[int], Operations] = {}
        if self.matches or any(self._policy(i).phases for i in range(len(self.clocks))):
            for keys in set(excluded.values()):
                baseline = trial._projection(horizon)
                for k in keys:
                    del baseline.running[k]
                baseline.wake = self.now
                baselines[keys] = baseline
        instant: Fraction | None = self.now
        groups: list[
            tuple[tuple[str, ...], list[tuple[Fraction, nm.EffectiveTimeCase]]]
        ] = []
        projected = []
        changing = self.next_gate_change is not None or bool(self.announced)
        # Only the candidate and timers it sets move with the start.
        # An already admitted job keeps its absolute deadlines.
        moving: set[Fraction] = set()
        if changing:
            moving.add(self.now)
            if key is not None:
                task = self.tasks[key]
                moving.update(self.now + Fraction(p.after) for p in task.phases)
                moving.add(self.now + Fraction(task.duration))
        joint: dict[tuple[int, ...], frozenset[int]] = {(): watched}
        while instant is not None:
            if instant > horizon:
                if key is not None and concerned:
                    if key in trial.running:
                        run = trial.running[key]
                        instant = run.start + Fraction(self.tasks[key].duration)
                    return {'kind': 'horizon', 'at': instant}
                break
            try:
                wake = trial._forecast_step(instant)
            except Contention as conflict:
                if not concerned:
                    return None
                return dict(kind='order', at=instant, members=trial.members(conflict))
            for keys, baseline in tuple(baselines.items()):
                try:
                    baseline._follow(trial)
                except Contention:
                    # No unambiguous counterfactual order at this instant.
                    del baselines[keys]
                    continue
                if keys.isdisjoint(trial.running) and baseline.wake is not None:
                    if wake is None or baseline.wake < wake:
                        wake = baseline.wake

            continuing = set()
            installed = set()
            shutdowns = trial._shutdowns() if key is not None and others else {}
            for k, keys in excluded.items():
                other = baselines.get(keys)
                # A down target stays unavailable in the branch without
                # its repair. A dropping target can still shed traffic.
                faults = other.active if other is not None else trial.active
                if shutdowns:
                    faults += tuple(f for j, f in shutdowns.items() if j not in keys)
                if trial._down(k, faults):
                    continue
                if trial._affects(k, other, keys):
                    continuing.add(k)
                elif k in changes and k not in trial.running:
                    at, lower = changes[k]
                    if lower:
                        continuing.add(k)
                    elif at == instant:
                        installed.add(k)
            affected = continuing | installed
            names = self._questions(affected, reviewed)
            relevant = not affected.isdisjoint(reviewed)
            if reviewed.isdisjoint(trial.running):
                # Timers in either forecast can still change withdrawals.
                # A timer difference alone never creates a gate question.
                other = baselines.get(frozenset(reviewed))
                if not reduced and (other is None or trial._same_reactions(other)):
                    wake = None
                elif wake is None or wake > horizon:
                    wake = None
                    if instant < horizon and (
                        reduced or not continuing.isdisjoint(reviewed)
                    ):
                        wake = horizon
                    elif key is not None and other is not None:
                        wake = trial._overrun(other, horizon)
            if self.announced and policies and key is not None:
                watched = trial._touched(key, policies, ())
                joint = {(): watched}
                concerned |= bool(watched)
            taken = watched
            if policies and others and key in trial.running:
                # Only work that is down now shares the blame: the group may be
                # out already, and stay out for this task when the others end.
                down = tuple(
                    k
                    for k, run in trial.running.items()
                    if k != key
                    and self.tasks[k].phases
                    and self.tasks[k].phases[run.phase].down
                )
                if down not in joint:
                    joint[down] = trial._touched(key, policies, down)
                taken |= joint[down]
                concerned = concerned or bool(taken)
            if taken and relevant:
                broken = self.resolver.broken(trial.active, trial._work())
                for i in sorted(taken):
                    if broken[i]:
                        group = self.time.groups[i]
                        if self.announced:
                            self._retry(key, moving, (), instant)
                        return dict(
                            kind='health',
                            policy=self._policy(i).name,
                            group=group.identity,
                            at=instant,
                            **_reading(broken[i][0]),
                        )
            if instant in moving and key is not None:
                for i, clock in enumerate(trial.clocks):
                    origin = clock.started
                    if origin is None:
                        origin = clock.since
                    elif clock.recovered is not None:
                        origin = clock.recovered
                    if origin in moving:
                        due = trial._deadline(i)
                        if due is not None:
                            moving.add(Fraction(due))
            if names:
                if not groups or groups[-1][0] != names:
                    groups.append((names, []))
                states = groups[-1][1]
                case = trial.case()
                if changing:
                    # Between two projected transitions only the known inputs
                    # to the check can change. Do not advance any health clocks.
                    states.append((instant, case))
                    # A rate increase contributes only at installation.
                    if installed:
                        names = self._questions(continuing, reviewed)
                    cursor = instant
                    while (
                        names and wake is not None and self.next_gate_change is not None
                    ):
                        at = self._boundary(names, cursor)
                        if at is None or at >= wake:
                            break
                        if groups[-1][0] != names:
                            groups.append((names, []))
                            states = groups[-1][1]
                        states.append((at, case))
                        cursor = at
                else:
                    # Equal forwarding can hide different cuts. Model combines
                    # each extra failure with the active faults and tasks down.
                    down_tasks = tuple(
                        k
                        for k, run in trial.running.items()
                        if self.tasks[k].phases and self.tasks[k].phases[run.phase].down
                    )
                    state = (
                        names,
                        case,
                        trial.active,
                        down_tasks,
                        tuple(trial.values.items()),
                    )
                    if state not in projected:
                        projected.append(state)
                        states.append((instant, case))
            instant = wake
        for names, states in groups:
            assert self.gate is not None
            # A clock tick alone does not change a static question.
            # Always check again at the actual shutdown boundary.
            signature = None
            if not states:
                continue
            if (
                not changing
                and len(groups) == 1
                and key is not None
                and key in self.pending
            ):
                signature = tuple(
                    (t - self.now, state)
                    for (t, _), state in zip(states, projected, strict=True)
                )
                previous = self.rejected.get(key)
                # Reuse the evidence only for an uninterrupted wait.
                # A new wait (e.g. another window) needs fresh instants.
                if (
                    previous is not None
                    and previous[0] == signature
                    and self.last_wait.get(key) is previous[1]
                ):
                    return previous[1]
            reason = self._check(
                GateRequest(
                    names,
                    self.now,
                    before,
                    tuple(
                        self.tasks[k]
                        for k, r in self.running.items()
                        if r.start == self.now
                    ),
                    self.tasks[key] if key is not None else None,
                    tuple(states),
                )
            )
            if reason:
                if moving:
                    checks = (
                        cast(nm.GateResult, reason.get('checks', ()))
                        if isinstance(reason, Mapping)
                        else ()
                    )
                    until = min(
                        (
                            Fraction(at)
                            for c in checks
                            if (at := c.get('at')) is not None
                        ),
                        default=None,
                    )
                    self._retry(key, moving, names, until)
                if key is not None and signature is not None:
                    self.rejected[key] = (signature, reason)
                return reason
        return None

    def _check(self, request: GateRequest) -> nm.RecordValue | None:
        assert self.gate is not None
        try:
            checks = self.gate(request)
        except Exception as error:
            raise CallbackError(error) from error
        if not isinstance(checks, tuple):
            raise TypeError(
                f'gate {request.questions!r} must return a GateResult tuple'
            )
        if not checks:
            return None
        for check in checks:
            if check['question'] not in request.questions:
                raise ValueError(
                    f'gate callback reported unrequested question {check["question"]!r}'
                )
            if check.get('at') not in {t for t, _ in request.states}:
                raise ValueError('gate check must identify a projected instant')
        reason = {k: _copy_record(v) for k, v in nm.gate_reason(checks).items()}
        if any('kind' in check for check in checks):
            raise GateStopped(reason)
        return reason

    def _intervals(self, key: int, end: Fraction, begin: str, finish: str) -> tuple:
        intervals = []
        opened = None
        for row in self.history.get(key, ()):
            if row.instant >= end:
                break
            if row.kind in (begin, finish):
                if opened is not None and row.instant > opened.instant:
                    intervals.append((opened.instant, row.instant, opened.phase))
                opened = row if row.kind == begin else None
        if opened is not None:
            intervals.append((opened.instant, end, opened.phase))
        return tuple(intervals)

    def outcomes(self, end: Fraction):
        """A last phase can complete at the excluded right edge without an event."""
        for key, task in self.tasks.items():
            waiting = key not in self.pairs
            finish = None
            for event in self.history.get(key, ()):
                if event.instant >= end:
                    break
                if event.kind == 'task_start':
                    waiting = False
                    finish = event.instant + Fraction(task.duration)
                elif event.kind == 'task_end':
                    yield task, 'complete', event.instant
                    finish = None
                elif event.kind in ('task_return', 'task_interrupt'):
                    waiting = event.kind == 'task_return'
                    finish = None
                elif event.kind in ('task_wait', 'task_withdrawn'):
                    waiting = event.kind == 'task_wait'
            if finish is not None:
                status = 'complete' if finish <= end else 'task_still_running'
                yield task, status, finish
            elif waiting:
                yield task, 'task_never_started', None

    def summary(self, end: Fraction) -> tuple[tuple[dict, ...], tuple[dict, ...]]:
        health = tuple(
            dict(
                group=group.identity,
                broken=tuple(
                    (a, b)
                    for a, b, _ in self._intervals(
                        i, end, 'health_broken', 'health_restored'
                    )
                ),
                drained=self._intervals(i, end, 'health_phase', 'health_end'),
            )
            for i, group in enumerate(self.time.groups)
        )
        plans: dict[str, dict] = {}
        if self.pairs:
            plans = {
                p.name: dict(plan=p.name, done=0, not_started=0, not_finished=0, end=0)
                for p in self.time.maintenance
            }
        for task, status, finish in self.outcomes(end):
            name = task.identity[0]
            row = plans.setdefault(
                name, dict(plan=name, done=0, not_started=0, not_finished=0, end=0)
            )
            if status == 'complete':
                assert finish is not None
                row['done'] += 1
                if row['end'] is not None:
                    row['end'] = max(row['end'], finish)
            else:
                row[
                    'not_started' if status == 'task_never_started' else 'not_finished'
                ] += 1
                row['end'] = None
        return health, tuple(plans.values())
