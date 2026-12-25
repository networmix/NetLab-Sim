"""One ready queue for operator work and automatic reactions."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from fractions import Fraction
from typing import TypeVar

RankValue = str | int | float | Fraction


def rank_key(rank: tuple[RankValue, ...] | None) -> tuple[tuple[int, RankValue], ...]:
    result: list[tuple[int, RankValue]] = []
    for value in rank or ():
        if isinstance(value, bool):
            result.append((0, value))
        elif (
            isinstance(value, (int, Fraction))
            or isinstance(value, float)
            and math.isfinite(value)
        ):
            result.append((1, value))
        elif isinstance(value, str):
            result.append((2, value))
        else:
            raise ValueError(f'invalid rank value: {value!r}')
    return tuple(result)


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
    # Start, campaign index and optional selection order within that campaign.
    campaign: tuple = ()


class Contention(Exception):
    """Several actions could start at once, exclude one another and have no
    order.
    """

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


def _decided(a: tuple, b: tuple) -> bool:
    """Whether *a* goes before *b* without a dispute. The selection order of
    targets breaks a tie only within one campaign.
    """
    if a[0] != b[0] or _ordered(a[1], b[1]):
        return True
    left, right = a[2], b[2]
    if not left or not right or a[1] != b[1]:
        return False
    if left[0] != right[0]:
        return True
    return bool(left[1] == right[1] and left[2] and right[2] and left[2] != right[2])


_Reason = TypeVar('_Reason')


def admit(
    tickets: Iterable[Ticket],
    denied: Callable[[int], _Reason | None],
    start: Callable[[int], None],
    wait: Callable[[int, _Reason], None],
    *,
    without: Callable[[int, frozenset[int]], _Reason | None],
    retry: bool = False,
) -> None:
    """Start every action that nothing denies, in the order of the queue.

    If a denied action could have started without the winners that are tied
    with it, the order matters and is in dispute. All tied winners are left out
    together in this test, since two of them can each fill a different limit
    that the action needs.
    """
    ranks = {t.key: (t.ready, rank_key(t.rank), t.campaign) for t in tickets}
    queue = sorted(ranks, key=ranks.__getitem__)
    first = True
    while queue:
        winners: list[int] = []
        waiting: list[int] = []
        changed = False
        for key in queue:
            reason = denied(key)
            if reason:
                peers = tuple(w for w in winners if not _decided(ranks[w], ranks[key]))
                if peers and not without(key, frozenset(peers)):
                    raise Contention((*peers, key))
                # Keep the reason and network at the original wait.
                if first:
                    wait(key, reason)
                waiting.append(key)
                continue
            start(key)
            winners.append(key)
            changed |= bool(waiting)
        # A later start can clear an earlier refusal. Each extra pass
        # removes at least one winner and keeps the original ticket order.
        if not retry or not changed:
            break
        queue = waiting
        first = False
