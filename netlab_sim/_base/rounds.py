"""Recompute until nothing changes: kinds, rounds and stage events.

The engine heap orders events by ``(time, priority, eid)``; it knows
nothing about dependencies. The coordinator turns kind priorities into
**rounds**: a round at time ``t`` is the set of kind runs scheduled at
``t`` before its ``ROUND_END`` sentinel. Work for a higher band that has
not run yet joins the active round; work at or below the round's visited
band frontier joins the successor round at the same time. Work due later
belongs to that later time. Every round counts against a convergence limit.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from heapq import heapify, heappop, heappush
from typing import Any, Callable, Protocol

from netlab_sim._base import core
from netlab_sim._base.exceptions import mark_published, published_failure

ROUND_END = core.DEFERRED + 8

COALESCE = 1
DEBOUNCE = 2


class Tree(Protocol):
    """An immutable state behind one root, replaced by a pure edit."""

    @property
    def state(self) -> Any: ...

    def update(self, fn: Callable[[Any], Any], origin: Any = ...) -> Any: ...


class Watcher(Protocol):
    """Told when an entity starts to wait for a kind, what else asks for the same
    run, and when it runs."""

    def wait(self, kind: int, entity: Any) -> None: ...

    def join(self, kind: int, entity: Any) -> None: ...

    def running(
        self, kind: int, entities: list[Any]
    ) -> AbstractContextManager[None]: ...


class ConvergenceError(RuntimeError):
    def __init__(
        self, time: core.SimTime, rounds: int, last_origins: tuple[Any, ...]
    ) -> None:
        super().__init__(f'{rounds} rounds at t={time}; last origins {last_origins}')
        self.time = time
        self.rounds = rounds
        self.last_origins = last_origins


class StageEvent(core.Event):
    """A pre-triggered event scheduled at a band priority (the pattern
    ``run(until)`` uses); ``callbacks`` run the coordinator."""

    __slots__ = ('kind', 'target', 'generation')

    def __init__(
        self,
        env: core.Environment,
        priority: int,
        delay: core.SimTime,
        callback: Callable[[core.Event], None],
        kind: int,
        target: core.SimTime,
        generation: int,
    ) -> None:
        self.env = env
        self.callbacks: list[core.EventCallback] | None = [callback]
        self._triggered = True
        self._value: Any = None
        self._ok = True
        self._defused = False
        self.kind = kind
        self.target = target
        self.generation = generation
        env.schedule(self, priority, delay)


def _check_delay(delay: core.SimTime) -> core.SimTime:
    if not (delay >= 0) or delay == float('inf'):
        raise ValueError(f'delay must be finite and non-negative, got {delay!r}')
    return delay


class Kind:
    """One band: pending work per entity plus the derivation to run."""

    def __init__(
        self,
        offset: int,
        mode: int,
        run: Callable[[Any, core.SimTime, list[Any]], Any],
        affected: Callable[[Any, Any], set[Any]],
        delay: Callable[[Any, Any], core.SimTime] | None = None,
        *,
        name: str = '',
        after_run: Callable[[core.SimTime, list[Any]], None] | None = None,
        park_retries: bool = False,
        keep_deadline: bool = False,
    ) -> None:
        self.offset = offset
        self.priority = core.DEFERRED + offset
        self.name = name
        self.mode = mode
        self.run = run
        self.affected = affected
        self.delay = delay
        # Also called when an observer raises after the commit.
        self.after_run = after_run
        self.keep_deadline = keep_deadline
        self.pending: dict[Any, tuple[core.SimTime, int]] = {}
        """entity → (deadline, ticket), authoritative over the lazy heap."""
        self._heap: list[tuple[core.SimTime, int, Any]] = []
        self._ticket = 0  # per-kind, independent of round generations
        self.retryable: dict[core.SimTime, dict[Any, int]] = {}
        # A parked run keeps what it captured outside runnable work until an
        # explicit retry. In particular, heap compaction must not restore them.
        self.parked: dict[Any, tuple[core.SimTime, int]] | None = (
            {} if park_retries else None
        )

    def _park_retry(
        self, entity: Any, deadline: core.SimTime, ticket: int | None = None
    ) -> None:
        assert self.parked is not None
        if ticket is None:
            self._ticket += 1
            ticket = self._ticket
        self.pending.pop(entity, None)
        self.parked[entity] = (deadline, ticket)

    def _enqueue(self, entity: Any, deadline: core.SimTime) -> None:
        self._ticket += 1
        self.pending[entity] = (deadline, self._ticket)
        # Unique tickets also prevent comparisons between unlike entity types.
        heappush(self._heap, (deadline, self._ticket, entity))
        self._compact()

    def _compact(self) -> None:
        # Each live pending entry has exactly one matching heap entry. Rebuild
        # only when stale entries outnumber live ones, amortizing the scan.
        if len(self._heap) > 2 * len(self.pending):
            self._heap = [(t, ticket, e) for e, (t, ticket) in self.pending.items()]
            heapify(self._heap)
        # This bounds only this kind's heap. Stale StageEvents stay in the
        # engine queue until consumed; generation and pending-deadline checks
        # make them harmless. Do not remove their scheduled/ROUND_END keys here.

    def _claim_due(
        self, now: core.SimTime, successor: set[Any] | None = None
    ) -> dict[Any, tuple[core.SimTime, int]]:
        claimed: dict[Any, tuple[core.SimTime, int]] = {}
        deferred: list[tuple[core.SimTime, int, Any]] = []
        while self._heap and self._heap[0][0] <= now:
            deadline, ticket, entity = heappop(self._heap)
            pending = self.pending.get(entity)
            if pending is None or pending[1] != ticket:
                continue
            # Retrying a failed batch must not claim fresh successor work.
            # Set these entries aside so they cannot hide an eligible ticket
            # behind them in the heap; preserve their deadlines and tickets.
            if successor is not None and entity in successor:
                deferred.append((deadline, ticket, entity))
                continue
            claimed[entity] = self.pending.pop(entity)
        for entry in deferred:
            heappush(self._heap, entry)
        self._compact()
        return claimed


class Pipeline:
    def __init__(
        self,
        env: core.Environment,
        tree: Tree,
        kinds: list[Kind],
        *,
        max_rounds_per_timestamp: int = 10_000,
        on_settled: Callable[[core.SimTime], None] | None = None,
    ) -> None:
        self.env = env
        self.tree = tree
        self.kinds = sorted(kinds, key=lambda k: k.priority)
        self.by_offset = {k.offset: k for k in self.kinds}
        self.max_rounds = max_rounds_per_timestamp
        self.on_settled = on_settled
        # Per-time round bookkeeping.
        self.round_time: core.SimTime | None = None
        self.round_gen: int = 0
        self.rounds_at_time: int = 0
        self._round_frontier = -1
        self.successor: dict[int, set[Any]] = {}
        self.scheduled: set[tuple[int, core.SimTime, int]] = set()
        self.round_end_scheduled: dict[core.SimTime, int] = {}
        self.last_origins: list[Any] = []
        self.suspended = False
        self.watcher: Watcher | None = None

    # -- dispatch from deltas -----------------------------------------------

    def on_delta(self, time: core.SimTime, origin: Any, delta: Any) -> None:
        if self.suspended:
            return
        state = self.tree.state
        for kind in self.kinds:
            entities = kind.affected(delta, state)
            if entities:
                self.mark(kind, entities, time, state)

    def mark(
        self,
        kind: Kind,
        entities: set[Any],
        now: core.SimTime,
        state: Any = None,
    ) -> None:
        st = self.tree.state if state is None else state
        for entity in sorted(entities, key=repr):
            delay = (
                _check_delay(kind.delay(st, entity)) if kind.delay is not None else 0
            )
            # A float zero would turn an exact time into a float.
            self.schedule_entity(kind, entity, now + (delay or 0), now)

    def schedule_entity(
        self, kind: Kind, entity: Any, target: core.SimTime, now: core.SimTime
    ) -> None:
        if kind.parked is not None and entity in kind.parked:
            return  # a fresh cause does not retry a parked run
        target = max(target, now)
        existing = kind.pending.get(entity)
        if kind.mode == COALESCE:
            if existing is not None and (kind.keep_deadline or existing[0] <= target):
                if self.watcher is not None:
                    self.watcher.join(kind.offset, entity)
                return  # joins the pending run
        else:
            if existing is not None and existing[0] == target:
                return
        kind._enqueue(entity, target)
        if self.watcher is not None:
            self.watcher.wait(kind.offset, entity)
        if target > now:
            self._ensure_event(kind, target, generation=0)
            return
        # Only forward work joins this round, even if a lower band never ran.
        # Retain the frontier between runs for interleaved NORMAL/URGENT events.
        if self.round_time == now and kind.offset <= self._round_frontier:
            self.successor.setdefault(kind.offset, set()).add(entity)
            return
        self._ensure_event(kind, now, self._generation_for(now))

    def round_open(self, time: core.SimTime) -> bool:
        """Whether a round at *time* is still going to end (``ROUND_END`` pending)."""
        return (
            self.round_time == time
            and self.round_end_scheduled.get(time) == self.round_gen
        )

    def round_of(self, time: core.SimTime) -> int:
        """Round index of a delta committed at *time* (0 for the first round)."""
        return self.round_gen if self.round_time == time else 0

    def _generation_for(self, time: core.SimTime) -> int:
        if self.round_time != time:
            self.round_time = time
            self.round_gen = 0
            self.rounds_at_time = 0
            self._round_frontier = -1
            self.successor = {}
        return self.round_gen

    def _ensure_event(self, kind: Kind, target: core.SimTime, generation: int) -> None:
        key = (kind.offset, target, generation)
        if key in self.scheduled:
            return
        self.scheduled.add(key)
        StageEvent(
            self.env,
            kind.priority,
            target - self.env.now,
            self._run_kind,
            kind.offset,
            target,
            generation,
        )
        if (
            target not in self.round_end_scheduled
            or self.round_end_scheduled[target] < generation
        ):
            self.round_end_scheduled[target] = generation
            StageEvent(
                self.env,
                ROUND_END,
                target - self.env.now,
                self._round_end,
                -1,
                target,
                generation,
            )

    # -- running -------------------------------------------------------------

    def _run_kind(self, event: core.Event) -> None:
        assert isinstance(event, StageEvent)
        now = self.env.now
        gen = self._generation_for(now)
        self.scheduled.discard((event.kind, event.target, event.generation))
        if event.generation != gen:
            return  # stale generation
        kind = self.by_offset[event.kind]
        # Claim before running: a cause raised by this very commit (the kind
        # re-dirtying itself) must create fresh work for the successor round.
        # ROUND_END clears successor eligibility when the next round opens.
        claimed = kind._claim_due(now, self.successor.get(kind.offset))
        due = sorted(claimed, key=repr)
        # A retry can revisit an earlier band without moving the frontier back.
        self._round_frontier = max(self._round_frontier, kind.offset)
        if not due:
            return
        self.last_origins.append((kind.name, now, gen))
        self.last_origins = self.last_origins[-8:]
        if self.watcher is None:
            self._run_due(kind, now, gen, claimed, due)
        else:
            with self.watcher.running(kind.offset, due):
                self._run_due(kind, now, gen, claimed, due)

    def _run_due(
        self,
        kind: Kind,
        now: core.SimTime,
        gen: int,
        claimed: dict[Any, tuple[core.SimTime, int]],
        due: list[Any],
    ) -> None:
        published = False
        try:
            try:
                self.tree.update(
                    lambda state: kind.run(state, now, due), ('kind', kind.name, gen)
                )
            except Exception as observer_error:
                published = published_failure(observer_error)
                if published and kind.after_run is not None:
                    try:
                        kind.after_run(now, due)
                    except Exception as finalization_error:
                        raise ExceptionGroup(
                            'publication observers and finalization failed',
                            [observer_error, finalization_error],
                        ) from None
                raise
            published = True
            if kind.after_run is not None:
                kind.after_run(now, due)
        except Exception as error:
            if published or published_failure(error):
                mark_published(error)
                # Published: the claimed work is consumed exactly once; an
                # observer failure is reported but never re-executes the run.
                raise
            if kind.parked is not None:
                for e in due:
                    kind._park_retry(e, *claimed[e])
                kind._compact()
                self.successor.get(kind.offset, set()).difference_update(due)
                raise
            retryable = kind.retryable.setdefault(now, {})
            for e in due:
                deadline, ticket = claimed[e]
                if e not in kind.pending:
                    kind.pending[e] = (deadline, ticket)
                    heappush(kind._heap, (deadline, ticket, e))
                retryable[e] = ticket
            raise

    def _round_end(self, event: core.Event) -> None:
        assert isinstance(event, StageEvent)
        now = self.env.now
        if event.generation != self.round_gen or self.round_time != now:
            return
        self.rounds_at_time += 1
        if self.rounds_at_time > self.max_rounds:
            raise ConvergenceError(now, self.rounds_at_time, tuple(self.last_origins))
        successor = self.successor
        if successor:
            self.round_gen += 1
            self._round_frontier = -1
            self.successor = {}
            gen = self.round_gen
            for offset in sorted(successor):
                kind = self.by_offset[offset]
                self._ensure_event(kind, now, gen)
            return
        # The round is closed: later work at this time starts a fresh round.
        self.round_gen += 1
        self._round_frontier = -1
        self.round_end_scheduled.pop(now, None)  # bookkeeping must not grow with time
        if self.on_settled is not None:
            self.on_settled(now)

    def retry(self) -> None:
        now = self.env.now
        for kind in self.kinds:
            if kind.parked is not None:
                parked, kind.parked = kind.parked, {}
                for entity in sorted(parked, key=repr):
                    # Normal scheduling enforces the visited-band frontier:
                    # a retry cannot publish again in the current round.
                    self.schedule_entity(kind, entity, now, now)
                continue
            if kind.retryable:
                for _t, entities in kind.retryable.items():
                    for e, ticket in entities.items():
                        pending = kind.pending.get(e)
                        # Newer requests (even completed/cancelled ones) win.
                        if pending is not None and pending[1] == ticket:
                            if pending[0] < now:
                                kind._enqueue(e, now)
                kind.retryable = {}
                self._ensure_event(kind, now, self._generation_for(now))


__all__ = [
    'COALESCE',
    'DEBOUNCE',
    'ROUND_END',
    'ConvergenceError',
    'Kind',
    'Pipeline',
    'StageEvent',
]
