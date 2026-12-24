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
) -> None:
    """Report a tie only if an actual start would block another eligible action.

    Input order is the display order for independent simultaneous actions.
    Memoize each gate decision only until the next change of state.
    """
    ranks = {t.key: (t.ready, _rank_key(t.rank)) for t in tickets}
    queue = sorted(ranks, key=ranks.__getitem__)
    checked: dict[int, _Reason | None] = {}
    peers: dict[int, list[int]] = {}

    def check(key: int) -> _Reason | None:
        if key not in checked:
            checked[key] = denied(key)
        return checked[key]

    for index, key in enumerate(queue):
        reason = check(key)
        if reason:
            wait(key, reason)
            continue
        ready, rank = ranks[key]
        eligible = []
        for j in range(index + 1, len(queue)):
            other = queue[j]
            when, other_rank = ranks[other]
            if when != ready:
                break
            if not _ordered(rank, other_rank) and not check(other):
                eligible.append(other)
                peers.setdefault(other, []).append(key)
        start(key)
        checked.clear()
        # A later, ranked start may legitimately block a peer. Only an
        # immediate change can be attributed to this unordered start.
        for other in eligible:
            if check(other):
                raise Contention((*peers[other], other))
