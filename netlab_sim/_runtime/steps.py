"""Why each derivation and agent run happened: the step that started its wait.

``Steps`` watches one simulation. The pipeline reports when an entity starts
to wait, when more work joins the wait and when it runs. Agents and transport
carry the step across timers and messages.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, NamedTuple

from netlab_sim._base.core import SimTime


@dataclass(frozen=True, slots=True)
class Cause:
    """The step that led here and what carried it, unless it followed at once."""

    step: int | None = None
    via: str | None = None
    """The name of a timer, or one of the carriers below."""

    event: int | None = None


MESSAGE, DATAGRAM, SESSION = '@message', '@datagram', '@session'


class Step(NamedTuple):
    kind: int
    """Pipeline offset of the kind that ran, or one of the controller's below."""
    entity: Any
    since: SimTime
    """Start of the wait."""
    time: SimTime
    """When it ran."""
    cause: Cause | None
    """None when the wait started with a change from outside the routers."""
    joined: tuple[tuple[SimTime, Cause], ...]
    """What came in during the wait. The run reads it but it did not set its time."""


CONTROLLER_READ, CONTROLLER = -1, -2
"""News waits for the controller's next read. Its answer waits for the routers."""


def _device(entity: Any) -> Any:
    return entity[0] if isinstance(entity, tuple) else entity


class Steps:
    def __init__(self, clock: Callable[[], SimTime]) -> None:
        self.rows: list[Step] = []
        self._clock = clock
        self._waits: dict[tuple[int, Any], tuple[SimTime, Cause | None]] = {}
        self._joined: dict[tuple[int, Any], list[tuple[SimTime, Cause]]] = {}
        self._batch: dict[Any, Cause] = {}
        self._external: dict[Any, Cause] = {}
        self._carried: Cause | None = None
        self._carrier_time: SimTime | None = None
        self._carriers: dict[Any, Cause] = {}
        self._source_events: dict[int, SimTime] = {}
        self._source_groups: dict[tuple[SimTime, int], set[int | None]] = defaultdict(
            set
        )
        self._operation_times: set[SimTime] = set()
        self.components: dict[str, int] = {}

    def here(self, entity: Any = None) -> Cause | None:
        """Return the cause on this entity, or an unambiguous cause in scope."""
        if self._batch:
            return self._within(self._batch, entity)
        if self._external:
            return self._within(self._external, entity)
        return self._carried

    def _within(self, rows: dict[Any, Cause], entity: Any) -> Cause | None:
        if entity in rows:
            return rows[entity]
        name = _device(entity)
        local = [cause for key, cause in rows.items() if _device(key) == name]
        if len(local) == 1:
            return local[0]
        component = self.components.get(name)
        candidates = local or [
            cause
            for key, cause in rows.items()
            if component is not None and self.components.get(_device(key)) == component
        ]
        for cause in candidates:
            if cause.event is None or cause.event != candidates[0].event:
                return None
        return candidates[-1] if candidates else None

    def carrier_origin(self, entity: Any) -> Cause | None:
        """Only a change of this port can arm its carrier timer."""
        if self._carrier_time != self._clock():
            return self.here(entity)
        return self._carriers.get(entity)

    def ambiguous(self, event: int | None, entity: Any) -> bool:
        at = self._source_events.get(event) if event is not None else None
        component = self.components.get(_device(entity))
        if at is None or component is None or at not in self._operation_times:
            return False
        return len(self._source_groups.get((at, component), ())) > 1

    @contextmanager
    def external(
        self,
        events: dict[Any, Cause],
        carriers: dict[Any, Cause] | None = None,
        *,
        operation: bool = False,
    ) -> Iterator[None]:
        before, self._external = self._external, events
        if carriers is not None:
            now = self._clock()
            if self._carrier_time != now:
                self._carrier_time = now
                self._carriers.clear()
            self._carriers.update(carriers)
            if operation:
                self._operation_times.add(now)
            for sources in (events, carriers):
                for entity, cause in sources.items():
                    component = self.components.get(_device(entity))
                    if component is not None:
                        self._source_groups[now, component].add(cause.event)
                        if cause.event is not None:
                            self._source_events[cause.event] = now
        try:
            yield
        finally:
            self._external = before

    def wait(self, kind: int, entity: Any) -> None:
        self.remember_wait(kind, entity, (self._clock(), self.here(entity)))

    def remember_wait(
        self, kind: int, entity: Any, origin: tuple[SimTime, Cause | None]
    ) -> None:
        """Record when the input changed, even if it has since been sampled again."""
        self._waits[kind, entity] = origin
        self._joined.pop((kind, entity), None)

    def join(self, kind: int, entity: Any) -> None:
        if (cause := self.here(entity)) is not None:
            self._joined.setdefault((kind, entity), []).append((self._clock(), cause))

    @contextmanager
    def running(self, kind: int, entities: list[Any]) -> Iterator[None]:
        """These entities run now. Whatever starts inside follows from them."""
        now = self._clock()
        for entity in entities:
            since, cause = self._waits.pop((kind, entity), (now, None))
            row = len(self.rows)
            joined = tuple(dict.fromkeys(self._joined.pop((kind, entity), ())))
            self.rows.append(Step(kind, entity, since, now, cause, joined))
            self._batch[entity] = Cause(
                row, event=None if cause is None else cause.event
            )
        try:
            yield
        finally:
            self._batch.clear()

    def add(
        self,
        kind: int,
        entity: Any,
        since: SimTime,
        cause: Cause | None,
        joined: tuple[tuple[SimTime, Cause], ...] = (),
    ) -> Cause:
        """Record a step that ends now and that no kind of the pipeline ran."""
        self.rows.append(Step(kind, entity, since, self._clock(), cause, joined))
        return Cause(len(self.rows) - 1, event=None if cause is None else cause.event)

    def ending(self, kinds: tuple[int, ...], entity: Any = None) -> Iterator[Cause]:
        """The steps of these kinds that ran at this instant, the last one first.

        With an *entity*, only its own steps, or those of a device by its name.
        """
        now = self._clock()
        for row in range(len(self.rows) - 1, -1, -1):
            step = self.rows[row]
            if step.time != now:
                return
            if step.kind in kinds and (
                entity is None or entity in (step.entity, _device(step.entity))
            ):
                yield Cause(row, event=None if step.cause is None else step.cause.event)

    @contextmanager
    def after(self, cause: Cause | None) -> Iterator[None]:
        """A timer or a message that an earlier step started arrives now."""
        before, self._carried = self._carried, cause
        try:
            yield
        finally:
            self._carried = before


__all__ = [
    'CONTROLLER',
    'CONTROLLER_READ',
    'DATAGRAM',
    'MESSAGE',
    'SESSION',
    'Cause',
    'Step',
    'Steps',
]
