"""Campaign ownership and clocks, independent of work admission."""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction

from netlab_sim._base.core import SimTime, held


@dataclass(slots=True)
class _Clock:
    stage: int = -1
    closed: bool = False
    displaced: bool = False
    finished: bool = False
    good: SimTime | None = None
    sick: SimTime | None = None
    reported: tuple[frozenset[int], int] | None = None
    lost: set[int] = field(default_factory=set)
    affected: set[int] = field(default_factory=set)


class Campaigns:
    """Track desired values and form one eligible patch per plan and target."""

    def __init__(self, specs, fields, stages):
        self.specs = specs
        self.stages = stages
        self.initial = {
            (target, f): value
            for f, column in enumerate(fields)
            for target, value in enumerate(column.initial)
        }
        self.clocks = [_Clock() for _ in self.specs]
        self.updates = [dict(c.set) for c in specs]
        self.index = [{t: i for i, t in enumerate(c.targets)} for c in self.specs]
        # Entries list actual installations, oldest first. The empty
        # history denotes the initial value. An admission pins a new
        # history, but only completion can put it into service.
        self.history: dict[tuple[int, int], tuple[int, ...]] = {}
        self.proposed: dict[tuple[int, int], tuple[int, ...]] = {}
        self.owner = {}
        self.entry = {}
        self.patches = {}
        self.requesters: dict[tuple[int, int], set[int]] = {}
        self.paused = {}
        self.priority = {}

    def _installed(self, k, target, owner, values):
        return all(
            values[target, f] == value
            for f, value in self.specs[k].set
            if owner.get((target, f)) == k
        )

    def _unhealthy(self, k, target, broken):
        return any(broken[g] for g in self.specs[k].judges[self.index[k][target]])

    def _assign(self, values, broken):
        owners = {}
        for k, c in enumerate(self.clocks):
            if c.stage < 0 or c.closed:
                continue
            for t in self.stages[k][c.stage]:
                for f, _ in self.specs[k].set:
                    owners[t, f] = k
        for pair in self.initial:
            old, new = self.owner.get(pair), owners.get(pair)
            if old == new:
                continue
            t, f = pair
            if old is not None and not self.clocks[old].closed:
                retained = any(
                    owners.get((t, j)) == old for j, _ in self.specs[old].set
                )
                if (
                    not retained
                    and self._installed(old, t, self.owner, values)
                    and self._unhealthy(old, t, broken)
                ):
                    self.clocks[old].lost.add(t)
            if new is not None:
                self.clocks[new].lost.discard(t)
        self.owner = owners

    def _open(self, k, emit):
        c = self.clocks[k]
        c.stage += 1
        c.good = c.sick = None
        for rank, t in enumerate(self.stages[k][c.stage]):
            self.entry.setdefault((k, t), (c.stage, rank))
        emit(k, 'stage', stage=c.stage)

    def _judge(self, k, now, values, broken, emit, schedule):
        clock, spec = self.clocks[k], self.specs[k]
        stage = spec.stages[clock.stage]
        targets = {t for (t, _), owner in self.owner.items() if owner == k}
        active = [t for t in targets if self._installed(k, t, self.owner, values)]
        unhealthy = {t for t in active if self._unhealthy(k, t, broken)}
        # A newly reclaimed target can already be unhealthy. Its failure
        # belongs after restoration, just as a final loss precedes displacement.
        if clock.displaced and targets:
            clock.displaced = False
            emit(k, 'restored')
        # Completions and faults precede a simultaneous takeover.
        affected = frozenset(unhealthy | clock.lost)
        new = affected - clock.affected
        if new:
            clock.affected.update(new)
            emit(
                k, 'affected', affected=len(clock.affected), targets=tuple(sorted(new))
            )
        ill = len(affected)
        total = len(targets) + len(clock.lost)
        healthy = len(active) - len(unhealthy)
        if not targets and not clock.displaced:
            clock.displaced = True
            clock.finished = False
            emit(k, 'displaced')
        sick = ill > (1 - stage.done) * total
        if sick and clock.reported != (affected, total):
            clock.reported = affected, total
            emit(k, 'sick', ill=ill, of=total, targets=tuple(sorted(affected)))
        elif not sick and clock.sick is not None:
            clock.reported = None
            emit(k, 'well')
        clock.sick = held(clock.sick, now, sick)
        if clock.sick is not None and stage.rollback is not None:
            due = clock.sick + Fraction(stage.rollback.after)
            if due <= now:
                clock.closed = True
                emit(k, 'closed', stage=clock.stage)
                return True
            schedule(due)
        good = bool(targets) and healthy >= stage.done * total
        clock.good = held(clock.good, now, good and not clock.finished)
        if clock.good is None:
            return False
        due = clock.good + Fraction(stage.hold)
        if due > now:
            schedule(due)
            return False
        if clock.stage + 1 < len(spec.stages):
            self._open(k, emit)
            return True
        clock.finished = True
        emit(k, 'finished', stage=clock.stage)
        return False

    def _plan(self, owner, target):
        stage = self.entry[owner, target][0]
        return self.specs[owner].stages[stage].plans[self.index[owner][target]]

    def _route(self, pair, current):
        target, field = pair
        owner = self.owner.get(pair)
        history = self.history.get(pair, ())
        if history and self.clocks[history[-1]].closed:
            source = history[-1]
            # A healthy successor installs its own value through its own
            # plan. Otherwise remove only what the closed release installed.
            if owner is None or owner < source or self.clocks[owner].sick is not None:
                rollback = self.specs[source].stages[self.clocks[source].stage].rollback
                plan = rollback.plans[self.index[source][target]]
                while history and self.clocks[history[-1]].closed:
                    history = history[:-1]
                value = (
                    self.updates[history[-1]][field] if history else self.initial[pair]
                )
                # A rollback to the value already in service needs no
                # work. The owner can still request its own installation.
                if value != current:
                    return source, plan, value, history
        if owner is None:
            return None
        plan = self._plan(owner, target)
        return owner, plan, self.updates[owner][field], (*history, owner)

    def _requests(self, values):
        self.paused.clear()
        self.priority.clear()
        self.proposed.clear()
        self.requesters.clear()
        wanted = {}
        for pair in self.initial:
            route = self._route(pair, values[pair])
            if route is None:
                continue
            k, plan, value, history = route
            if values[pair] == value:
                continue
            # A paused successor keeps its place even while another
            # plan is removing the closed release from this target.
            owner = self.owner.get(pair)
            if (
                owner is not None
                and owner > k
                and self.updates[owner][pair[1]] != values[pair]
            ):
                waiting = self._plan(owner, pair[0]), pair[0]
                self.paused[waiting] = self.specs[owner].name
            key = plan, pair[0]
            c = self.clocks[k]
            if c.sick is not None and not c.closed:
                self.paused[key] = self.specs[k].name
                continue
            self.proposed[pair] = history
            wanted.setdefault(key, []).append((pair, value))
            self.requesters.setdefault(key, set()).add(k)
            start = self.specs[k].start
            earlier = self.priority.get(key)
            if earlier is None or start < earlier[0]:
                self.priority[key] = start, k, *self.entry[k, pair[0]]
            elif start == earlier[0] and k != earlier[1]:
                # A job shared by simultaneous campaigns has no unique
                # selection order with which to break a tie.
                self.priority[key] = start, None, None, None
        self.patches = {key: tuple(sorted(patch)) for key, patch in wanted.items()}
        for key in self.patches:
            self.paused.pop(key, None)

    def advance(self, now, values, broken, emit):
        """Settle simultaneous decisions before handing work to the ready queue."""
        for k, spec in enumerate(self.specs):
            if spec.start == now and self.clocks[k].stage < 0:
                self._open(k, emit)
        while True:
            self._assign(values, broken)
            future = [Fraction(s.start) for s in self.specs if s.start > now]
            changed = False
            for k, c in enumerate(self.clocks):
                if c.stage >= 0 and not c.closed:
                    changed |= self._judge(k, now, values, broken, emit, future.append)
            if not changed:
                break
        self._requests(values)
        return min(future, default=None)


def _matches(fault, fields, values) -> bool:
    return tuple(values[fault.target, f] for f in fields) in fault.carriers


def releases(fault, fields, values) -> bool:
    """Whether these values end the fault. A fault with a repair time is not
    released, because a forecast cannot know its repair.
    """
    return fault.lasts is None and not _matches(fault, fields, values)


class ValueFaults:
    """The faults that depend on installed values. Each fires once while its
    value stays matched, and one with a repair time lasts for that time even if
    the value changes.
    """

    def __init__(self, faults, field_count, horizon):
        self.faults = faults
        self.fields = range(field_count)
        self.horizon = horizon
        self.active = {}
        self.entered: list[SimTime | None] = [None] * len(faults)

    def advance(self, now, values):
        """Return stopped indices, new intervals by index and the next deadline."""
        ended = []
        starts = {}
        future = []
        for i, fault in enumerate(self.faults):
            carrier = _matches(fault, self.fields, values)
            # A new exposure can begin during repair. A deadline inside
            # that outage is spent, but one at its right edge still fires.
            if fault.start is None:
                self.entered[i] = held(self.entered[i], now, carrier)
            if i in self.active:
                if fault.lasts is None:
                    if carrier:
                        continue
                elif self.active[i] > now:
                    future.append(self.active[i])
                    continue
                del self.active[i]
                ended.append(i)
            if fault.start is not None and now < fault.start:
                future.append(Fraction(fault.start))
                continue
            if not carrier:
                continue
            if fault.start is None:
                since = self.entered[i]
                assert since is not None
                due = since + Fraction(fault.after)
            elif fault.lasts is not None:
                due = Fraction(fault.start)
            else:
                due = now
            if due > now:
                future.append(due)
            elif due == now:
                stop = (
                    self.horizon if fault.lasts is None else now + Fraction(fault.lasts)
                )
                if stop > now:
                    self.active[i] = stop
                    starts[i] = (now, stop)
                    if fault.lasts is not None:
                        future.append(stop)
        return tuple(ended), starts, min(future, default=None)
