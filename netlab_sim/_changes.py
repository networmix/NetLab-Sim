"""Collect simultaneous inputs in model time and wake work once per batch."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Generic, Protocol, TypeVar

from netlab_sim._base.core import SimTime

_Fault = TypeVar('_Fault')
_Interval = tuple[SimTime, SimTime] | None


class Timeline(Protocol):
    def next_change(self, after: Fraction) -> SimTime | None: ...

    def changed_at(self, at: Fraction) -> tuple[str, ...]: ...

    def amounts(self, at: Fraction) -> tuple[int | float | Fraction, ...]: ...


@dataclass(slots=True)
class Batch(Generic[_Fault]):
    faults: list[tuple[str, int, _Fault, _Interval]] = field(default_factory=list)
    notices: list[_Fault] = field(default_factory=list)
    work: bool = False
    offers: Timeline | None = None

    @property
    def wakes_work(self) -> bool:
        return self.work or bool(self.faults) or bool(self.notices)


class Changes(Generic[_Fault]):
    """Reserve each instant on the caller's clock. Leave payloads to the caller."""

    def __init__(self, horizon: Fraction, reserve: Callable[[Fraction], None]):
        self.horizon = horizon
        self._reserve = reserve
        self._pending: dict[Fraction, Batch[_Fault]] = {}
        self._fault_id = 0

    def _at(self, instant: Fraction) -> Batch[_Fault]:
        if instant not in self._pending:
            self._reserve(instant)
            self._pending[instant] = Batch()
        return self._pending[instant]

    def work(self, instant: Fraction | None) -> None:
        if instant is not None and instant < self.horizon:
            self._at(instant).work = True

    def fault(
        self,
        start: SimTime,
        end: SimTime,
        fault: _Fault,
        *,
        authored: bool = False,
        known_from: SimTime | None = None,
    ) -> None:
        if start == end or start >= self.horizon:
            return
        if known_from is not None:
            self._at(Fraction(known_from)).notices.append(fault)
        self._fault_id += 1
        interval = (start, end) if authored else None
        self._at(Fraction(start)).faults.append(
            ('start', self._fault_id, fault, interval)
        )
        if end < self.horizon:
            self._at(Fraction(end)).faults.append(
                ('end', self._fault_id, fault, interval)
            )

    def offers(self, timeline: Timeline, after: Fraction = Fraction(0)) -> None:
        """Queue just the next boundary, even when rounded units stay equal."""
        at = timeline.next_change(after)
        if at is None or at >= self.horizon:
            return
        if at <= after:
            raise ValueError('offer instants must be strictly increasing')
        self._at(Fraction(at)).offers = timeline

    def take(
        self,
        instant: Fraction,
        finish: Callable[[Fraction, Batch[_Fault]], None] | None,
    ) -> Batch[_Fault]:
        # A completion can still add a fault at this instant.
        batch = self._pending[instant]
        if finish is not None and batch.wakes_work:
            finish(instant, batch)
        return self._pending.pop(instant)
