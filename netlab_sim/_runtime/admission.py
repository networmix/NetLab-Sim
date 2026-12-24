"""One ready queue for operator work and automatic reactions."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from fractions import Fraction
from typing import TypeVar

from netlab_sim._runtime.maintenance import RankValue, _rank_key


def opening(
    now: Fraction,
    duration: Fraction,
    start: Fraction,
    end: Fraction,
    period: Fraction | None,
) -> Fraction | None:
    """Earliest start at or after now that fits in one occurrence."""
    if duration > end - start:
        return None
    if now <= start:
        return start
    if period is not None:
        shift = ((now - start) // period) * period
        start, end = start + shift, end + shift
    if now + duration <= end:
        return now
    return None if period is None else start + period


@dataclass(frozen=True, slots=True)
class Ticket:
    key: int
    ready: Fraction
    rank: tuple[RankValue, ...]


class Contention(Exception):
    """Simultaneously eligible actions need an explicit ordering."""

    def __init__(self, keys: tuple[int, ...]):
        self.keys = keys
        super().__init__(keys)


def _ordered(a: tuple, b: tuple) -> bool:
    for (ka, va), (kb, vb) in zip(a, b, strict=False):
        if ka != kb:
            return False
        if va != vb:
            return True
    return False


_Reason = TypeVar('_Reason')


def admit(
    tickets: Iterable[Ticket],
    denied: Callable[[int], _Reason | None],
    start: Callable[[int], None],
    wait: Callable[[int, _Reason], None],
    *,
    without: Callable[[int, int], _Reason | None],
) -> None:
    """Only eligible actions whose relative order matters can be in dispute.

    The calendar can also remove an earlier winner from a trial. That
    detects ties across a ranked start when a limit has several slots.
    """
    ranks = {t.key: (t.ready, _rank_key(t.rank)) for t in tickets}
    queue = sorted(ranks, key=ranks.__getitem__)
    winners: list[int] = []
    for key in queue:
        reason = denied(key)
        ready, rank = ranks[key]
        if reason:
            peers = tuple(
                w
                for w in winners
                if ranks[w][0] == ready
                and not _ordered(rank, ranks[w][1])
                and not without(key, w)
            )
            if peers:
                raise Contention((*peers, key))
            wait(key, reason)
            continue
        start(key)
        winners.append(key)
