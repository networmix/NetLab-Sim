"""Collect covered load intervals and enforce a question-wide size budget."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable
from fractions import Fraction
from typing import TYPE_CHECKING

from netlab_sim._model import forwarding as fw
from netlab_sim._model.flows import edge_of_location
from netlab_sim.bgp import highest_averages

if TYPE_CHECKING:
    from netlab_sim._adapter import ModelNetwork
    from netlab_sim._model.flows import PlacementReport

_LOAD_SIZE_LIMIT = 16 * 1024**2
_Direction = tuple[str, str, str]
_DirectedEdge = tuple[int, _Direction, int]
_Exact = int | Fraction
_Interval = tuple[_Exact, _Exact, _Exact, _Exact]
_LoopInterval = tuple[_Exact, _Exact]
_LossPlace = tuple[str, _Direction | str, str, int]
_LossKey = tuple[str, int | str, str, int]
_LossInterval = tuple[_Exact, _Exact, _Exact]
_RunSeries = tuple[
    tuple[tuple[_Interval, ...], ...],
    tuple[_LoopInterval, ...],
    dict[_LossKey, list[_LossInterval]],
]


_DOWN = {fw.LINK_DOWN, fw.RX_DOWN, fw.EGRESS_DOWN, fw.IFACE_DOWN}
_REASON = {
    **dict.fromkeys(_DOWN, 'down'),
    fw.ELEMENT_DROP: 'drop',
    fw.CONGESTION: 'capacity',
    fw.HARD_DRAIN: 'hard_drain',
    fw.LOOP: 'loop',
    fw.NO_ROUTE: 'no_route',
    # A class without a tunnel to the end that the route names.
    fw.POLICY_DOWN: 'no_route',
    # A router without the next part of a tunnel that is installed in parts.
    fw.SID_UNKNOWN: 'no_route',
}


def loss_cause(reason: str) -> str:
    return _REASON.get(reason) or reason.lower()


def loss_units(
    model: ModelNetwork, edges: tuple[_DirectedEdge, ...], report: PlacementReport
) -> dict[_LossPlace, int]:
    """Attribute placement losses in quanta before selecting the recorded directions."""
    directions = {edge: key for edge, key, _ in edges}
    losses: dict[_LossPlace, int] = defaultdict(int)
    for flow in model.flows:
        demand = report.demands[flow.id]
        arrivals = None
        for reason, where, amount in demand.drops:
            units, cause = int(amount), loss_cause(reason)
            if not units:
                continue
            edge = edge_of_location(where)
            if edge is not None:
                side = 'in' if reason == fw.LOOP else 'out'
                losses[side, directions[edge], cause, flow.priority] += units
                continue
            if arrivals is None:
                # The per-demand edge counts include every attempted transmission.
                arrivals = {edge: int(value) for edge, value in demand.edges}
                for _, place, value in demand.drops:
                    dropped_edge = edge_of_location(place)
                    if dropped_edge is not None:
                        arrivals[dropped_edge] -= int(value)
            node = model.nodes[model.node_rows[where]]
            inputs = [
                (directions[edge], arrivals[edge])
                for edge in sorted(arrivals)
                if arrivals[edge] and directions[edge][2] == node
            ]
            places: list[tuple[str, _Direction | str]] = [
                ('in', key) for key, _ in inputs
            ]
            weights = [value for _, value in inputs]
            if model.nodes[flow.source] == node:
                places.append(('at', node))
                weights.append(int(demand.offered))
            for (side, key), lost in zip(
                places, highest_averages(units, weights), strict=True
            ):
                if lost:
                    losses[side, key, cause, flow.priority] += lost
    return losses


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
        self._runs: list[
            tuple[
                list[list[_Interval]],
                list[_LoopInterval],
                dict[_LossKey, list[_LossInterval]],
            ]
        ] = []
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
            len('{"loads":[{"scope":,"directions":[],"loop_intervals":[],"loss":[]}]},')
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
            self._runs.append(([[] for _ in self._positions], [], {}))
            self._end_bytes = 0

    def measure(
        self,
        start: _Exact,
        end: _Exact,
        edges: Iterable[_DirectedEdge],
        report: PlacementReport,
        losses: Iterable[tuple[_LossPlace, int]] = (),
    ) -> None:
        if self.exceeded or end <= start:
            return
        directions, loops, loss_rows = self._runs[-1]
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
            reason == fw.LOOP and amount > 0
            for demand in report.demands.values()
            for reason, _, amount in demand.drops
        ):
            if loops and loops[-1][1] == start:
                if not end_growth or self._charge(end_growth):
                    loops[-1] = loops[-1][0], end
            elif self._charge(4 + start_bytes + end_bytes):
                loops.append((start, end))

        if self.exceeded:
            return
        for (side, place, cause, priority), units in losses:
            position = place if isinstance(place, str) else self._positions.get(place)
            if position is None:
                continue
            key = side, position, cause, priority
            rows = loss_rows.get(key)
            if rows is None:
                place_bytes = (
                    _text_bytes(position)
                    if isinstance(position, str)
                    else _integer_bytes(position)
                )
                cost = len('{"":,"cause":,"priority":,"intervals":[]},')
                if not self._charge(
                    cost
                    + len(side)
                    + place_bytes
                    + _text_bytes(cause)
                    + _integer_bytes(priority)
                ):
                    return
                rows = loss_rows[key] = []
            value = units * self._q
            if rows and rows[-1][1:] == (start, value):
                if end_growth and not self._charge(end_growth):
                    return
                rows[-1] = rows[-1][0], end, value
            elif self._charge(5 + start_bytes + end_bytes + _number_bytes(value)):
                rows.append((start, end, value))
            else:
                return

    def finish(self) -> tuple[_RunSeries, ...] | None:
        """Transfer all run series in simulation order, or no series on overflow."""
        if self.exceeded:
            return None

        result = tuple(
            (tuple(map(tuple, directions)), tuple(loops), loss)
            for directions, loops, loss in self._runs
        )
        self._runs.clear()
        self._positions.clear()
        return result
