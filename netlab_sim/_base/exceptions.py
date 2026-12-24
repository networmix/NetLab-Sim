"""Exceptions raised by ``netlab_sim``."""

from __future__ import annotations

from typing import Any


class EmptySchedule(Exception):
    """Raised when there are no further events to process."""


class Interrupt(Exception):
    """Thrown into a process when it is interrupted.

    The ``cause`` attribute provides the reason for the interrupt, if any.
    """

    def __init__(self, cause: Any = None) -> None:
        super().__init__(cause)

    def __str__(self) -> str:
        return f'{self.__class__.__name__}({self.cause!r})'

    @property
    def cause(self) -> Any:
        """The cause of the interrupt, or ``None``."""
        return self.args[0]


def mark_published(error: BaseException) -> None:
    """Mark *error* as raised by an observer after the commit was published:
    the new root stands and the work that produced it is consumed."""
    try:
        error.netlab_sim_published = True  # type: ignore[attr-defined]
    except Exception:  # pragma: no cover - exotic exception types
        pass


def published_failure(error: BaseException) -> bool:
    """Whether *error* came from an observer after a successful publication."""
    return bool(getattr(error, 'netlab_sim_published', False))
