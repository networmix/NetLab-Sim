"""Collect covered load intervals and enforce a question-wide size budget."""

from __future__ import annotations

import json
from collections.abc import Iterable
from fractions import Fraction
from typing import TYPE_CHECKING

from netlab_sim._model.forwarding import LOOP

if TYPE_CHECKING:
    from netlab_sim._model.flows import PlacementReport

_LOAD_SIZE_LIMIT = 16 * 1024**2
_Direction = tuple[str, str, str]
_DirectedEdge = tuple[int, _Direction, int]
_Exact = int | Fraction
_Interval = tuple[_Exact, _Exact, _Exact, _Exact]
_LoopInterval = tuple[_Exact, _Exact]
_RunSeries = tuple[tuple[tuple[_Interval, ...], ...], tuple[_LoopInterval, ...]]


def _integer_bytes(value: int) -> int:
    # 1234 / 4096 is slightly above log10(2).
    return (abs(value).bit_length() * 1234 >> 12) + 1 + (value < 0)


def _number_bytes(value: _Exact) -> int:
    size = _integer_bytes(value.numerator)
    if value.denominator != 1:
        size += 3 + _integer_bytes(value.denominator)  # Quotes and slash.
    return size


def _text_bytes(value: str) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode())


class LoadCollector:
    """Own all series for one question until the caller takes the finished rows."""

    def __init__(
        self,
        scope: tuple[str, str],
        directions: tuple[_Direction, ...],
        study_count: int,
        q: Fraction,
        *,
        limit: int = _LOAD_SIZE_LIMIT,
    ) -> None:
        self.size = 0
        self.exceeded = False
        self._limit = limit
        self._q = int(q) if q.denominator == 1 else q
        self._end_bytes = 0
        self._runs: list[tuple[list[list[_Interval]], list[_LoopInterval]]] = []
        self._positions: dict[_Direction, int] = {}
        # Price the load fields as compact UTF-8 JSON, allowing a trailing comma
        # for each array element. Each study writes its own roster.
        scope_bytes = len('{"kind":,"address":}') + sum(map(_text_bytes, scope))
        study_bytes = (
            len(
                '{"load_basis":"traffic","scopes":[{"scope":,"directions":[]}],"runs":[]},'
            )
            + scope_bytes
        )
        self._run_bytes = (
            len('{"loads":[{"scope":,"directions":[],"loop_intervals":[]}]},')
            + scope_bytes
            + len('{"intervals":[]},') * len(directions)
        )
        for direction in directions:
            study_bytes += len('{"link":,"from":,"to":},') + sum(
                map(_text_bytes, direction)
            )
        if self._charge(study_count * study_bytes):
            self._positions = {direction: i for i, direction in enumerate(directions)}

    def _charge(self, cost: int) -> bool:
        self.size += cost
        if self.size <= self._limit:
            return True
        self.exceeded = True
        self._runs.clear()
        self._positions.clear()
        return False

    def start_run(self) -> None:
        """Reserve the run wrapper and its empty direction rows before measurement."""
        if not self.exceeded and self._charge(self._run_bytes):
            self._runs.append(([[] for _ in self._positions], []))
            self._end_bytes = 0

    def measure(
        self,
        start: _Exact,
        end: _Exact,
        edges: Iterable[_DirectedEdge],
        report: PlacementReport,
    ) -> None:
        if self.exceeded or end <= start:
            return
        directions, loops = self._runs[-1]
        start_bytes = _number_bytes(start)
        # A later rational time can have shorter text. Keep the highest end
        # width seen in this run and only charge growth when extending a row.
        end_bytes = max(self._end_bytes, _number_bytes(end))
        end_growth = end_bytes - self._end_bytes
        self._end_bytes = end_bytes

        for edge, direction, present in edges:
            position = self._positions.get(direction)
            if position is None:
                continue
            if present & (1 << (edge & 1)):
                value = int(report.carried[edge]) * self._q
                capacity = int(report.capacity[edge]) * self._q
            else:
                value = capacity = 0
            rows = directions[position]
            if rows and rows[-1][2:] == (value, capacity) and rows[-1][1] == start:
                if end_growth and not self._charge(end_growth):
                    return
                rows[-1] = rows[-1][0], end, value, capacity
            else:
                # Brackets, three field separators and one array separator.
                cost = (
                    6
                    + start_bytes
                    + end_bytes
                    + _number_bytes(value)
                    + _number_bytes(capacity)
                )
                if not self._charge(cost):
                    return
                rows.append((start, end, value, capacity))

        if any(
            reason == LOOP and amount > 0
            for demand in report.demands.values()
            for reason, _, amount in demand.drops
        ):
            if loops and loops[-1][1] == start:
                if not end_growth or self._charge(end_growth):
                    loops[-1] = loops[-1][0], end
            elif self._charge(4 + start_bytes + end_bytes):
                loops.append((start, end))

    def finish(self) -> tuple[_RunSeries, ...] | None:
        """Transfer all run series in simulation order, or no series on overflow."""
        if self.exceeded:
            return None
        result = tuple(
            (tuple(map(tuple, directions)), tuple(loops))
            for directions, loops in self._runs
        )
        self._runs.clear()
        self._positions.clear()
        return result
