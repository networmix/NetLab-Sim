"""Observation: settled deliveries and stats (the log lives in ``timeline``).

Deltas are dispatched to internal hooks synchronously at commit; public
subscribers are served by **separate events per delivery** released at
``SETTLED`` after the last round of the timestamp, each carrying the
triggering delta and the ``settled_root`` captured just before delivery.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

from netlab_sim._base import core
from netlab_sim._base.core import SimTime
from netlab_sim._model.state import NetworkState, StateDelta

SETTLED = core.DEFERRED + 9

Subscriber = Callable[[SimTime, Any, StateDelta, NetworkState], None]


class EventBus:
    def __init__(self, env: core.Environment, network: Any) -> None:
        self.env = env
        self.network = network
        self._subscribers: tuple[Subscriber, ...] = ()
        self._waiters: list[tuple[core.Event, Callable[[StateDelta], bool]]] = []
        self._queued: list[tuple[SimTime, Any, StateDelta]] = []

    def subscribe(self, callback: Subscriber) -> Callable[[], None]:
        self._subscribers = self._subscribers + (callback,)

        def unsubscribe() -> None:
            self._subscribers = tuple(s for s in self._subscribers if s is not callback)

        return unsubscribe

    def wait_for(self, predicate: Callable[[StateDelta], bool]) -> core.Event:
        ev = core.Event(self.env)
        self._waiters.append((ev, predicate))
        return ev

    def enqueue(self, time: SimTime, origin: Any, delta: StateDelta) -> None:
        self._queued.append((time, origin, delta))

    def release(self, time: SimTime) -> None:
        """Called at the end of the last round of *time*: one SETTLED
        event per (delivery, subscriber)."""
        queued, self._queued = self._queued, []
        for t, origin, delta in queued:
            for sub in self._subscribers:
                self.env.call_at(
                    self.env.now,
                    lambda sub=sub, t=t, origin=origin, delta=delta: sub(
                        t, origin, delta, self.network.state
                    ),
                    SETTLED,
                )
            remaining = []
            for ev, pred in self._waiters:
                if pred(delta):
                    self.env.call_at(
                        self.env.now,
                        lambda ev=ev, delta=delta: _succeed_settled(
                            ev, delta, self.network.state
                        ),
                        SETTLED,
                    )
                else:
                    remaining.append((ev, pred))
            self._waiters = remaining


def _succeed_settled(ev: core.Event, delta: StateDelta, root: NetworkState) -> None:
    if not ev.triggered:
        ev.succeed((delta, root))


@dataclass(frozen=True, slots=True)
class StatAggregate:
    count: int
    sum: float
    min: float
    max: float
    last: float
    last_time: SimTime


class Stats:
    """Constant retention per key, with optional bounded diagnostic samples.

    ``aggregates`` always covers every increment. ``samples=N`` retains only
    the last N (time, value) pairs per key in ``samples``.
    """

    def __init__(self, *, samples: int = 0) -> None:
        if isinstance(samples, bool) or not isinstance(samples, int) or samples < 0:
            raise ValueError('samples must be a non-negative integer')
        self._sample_limit = samples
        self.aggregates: dict[str, StatAggregate] = {}
        self.samples: dict[str, deque[tuple[SimTime, float]]] = {}

    def add(self, name: str, time: SimTime, value: float = 1.0) -> None:
        old = self.aggregates.get(name)
        self.aggregates[name] = (
            StatAggregate(
                old.count + 1,
                old.sum + value,
                min(old.min, value),
                max(old.max, value),
                value,
                time,
            )
            if old
            else StatAggregate(1, value, value, value, value, time)
        )
        if self._sample_limit:
            if name not in self.samples:
                self.samples[name] = deque(maxlen=self._sample_limit)
            self.samples[name].append((time, value))
