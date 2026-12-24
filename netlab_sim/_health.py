"""One continuous observation clock per bound policy and group."""

from __future__ import annotations

from dataclasses import dataclass

from netlab_sim._core import SimTime


@dataclass(slots=True)
class HealthClock:
    """Observe the state after simultaneous repairs and failures, before deadlines.

    A blocked reaction stays ready while the group is unhealthy. Admission
    starts the phase clock. Recovery holds the current drain until release.
    """

    broken: tuple[int, ...] = ()
    since: SimTime | None = None
    recovered: SimTime | None = None
    started: SimTime | None = None
    phase: int = 0

    def observe(self, now: SimTime, broken: tuple[int, ...]) -> None:
        if broken:
            if not self.broken:
                self.since = now
            self.recovered = None
        elif self.broken:
            self.since = None
            if self.started is not None:
                self.recovered = now
        self.broken = broken

    def start(self, now: SimTime) -> None:
        self.started = now
        self.phase = 0

    def release(self) -> None:
        self.started = self.recovered = None

    def deadline(
        self, delay: SimTime, hold: SimTime, next_phase: SimTime | None = None
    ) -> SimTime | None:
        """Next start, release or escalation. A past deadline is already due."""
        if self.started is None:
            return None if self.since is None else self.since + delay
        if self.recovered is not None:
            return self.recovered + hold
        return None if next_phase is None else self.started + next_phase
