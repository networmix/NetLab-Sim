"""The rules of BGP and of dividing whole units, without a clock.

Simulated routers and solvers that compute only the settled state share them.
"""

import heapq
from collections import defaultdict
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from fractions import Fraction
from itertools import groupby
from typing import Generic, NamedTuple, Protocol, TypeVar

_Peer = TypeVar('_Peer')
_Mesh = TypeVar('_Mesh')
_Vertex = TypeVar('_Vertex')
_Node = TypeVar('_Node')
_Line = TypeVar('_Line', int, tuple[int, int])
_Item = TypeVar('_Item', contravariant=True)
_Leg = TypeVar('_Leg')
_Key = TypeVar('_Key', int, str)
_Port = TypeVar('_Port', int, str)


@dataclass(frozen=True, slots=True)
class Path:
    """A BGP path to one destination, as a router receives or originates it."""

    as_path: tuple[int, ...] = ()
    local_pref: int = 100
    next_hop: int | None = None
    """The loopback of the router where traffic leaves the AS, None on a port."""


def select(
    candidates: Iterable[tuple[_Peer, Path, int]],
    asn: int,
    drain_asn: int,
    multipath: bool,
    allowas_in: int = 0,
) -> list[tuple[_Peer, Path]]:
    """Usable best paths, with the path to announce first (RFC 4271 §9.1).

    A path with the router's own AS number more than *allowas_in* times is a loop.
    """
    winners: list[tuple[_Peer, Path]] = []
    best = None
    for peer, path, cost in candidates:
        if path.as_path.count(asn) > allowas_in:
            continue
        rank = (-path.local_pref, len(path.as_path), path.next_hop is not None, cost)
        if best is None or rank < best:
            best = rank
            winners.clear()
        if rank == best:
            winners.append((peer, path))
    if len(winners) > 1:

        def order(
            item: tuple[_Peer, Path],
        ) -> tuple[bool, tuple[tuple[bool, int], ...]]:
            numbers = item[1].as_path
            return drain_asn in numbers, tuple((n == drain_asn, n) for n in numbers)

        winners.sort(key=order)
    return winners if multipath else winners[:1]


def announce(
    path: Path,
    asn: int,
    drain_asn: int,
    extra: int,
    internal: int | None,
    own_only: bool = False,
) -> Path | None:
    """Export externally or with an internal next hop (RFC 4271 §§5.1.2, 9.2).

    With *own_only* an external peer gets only routes with an empty AS path.
    """
    if internal is None:
        if own_only and path.as_path:
            return None
        return Path((asn,) * (1 + extra) + path.as_path)
    if path.next_hop is not None:
        return None
    lead = (drain_asn,) * extra if path.as_path else ()
    return Path(lead + path.as_path, path.local_pref, internal)


def highest_averages(units: int, weights: list[int] | list[Fraction]) -> list[int]:
    """Allocate whole units by weight / (already allocated + 1), in input tie order.

    All the quotients for the proportional floors are at least total/units,
    and all the remaining quotients are smaller. Thus only the fewer than
    len(weights) units after the floors need the priority queue.
    """
    total = sum(weights)
    if not units or not total:
        return [0] * len(weights)
    if len(weights) == 1:
        return [units]
    allocated = [w * units // total for w in weights]
    rest = units - sum(allocated)
    if rest:
        # Two quotients of whole weights that differ do so by at least one part in
        # the product of their divisors, so they differ after this factor too.
        exact = (units + 1) ** 2

        def rank(i: int) -> tuple[int | Fraction, int]:
            weight = weights[i]
            if isinstance(weight, int):
                return -(weight * exact // (allocated[i] + 1)), i
            return -(weight / (allocated[i] + 1)), i

        queue = [rank(i) for i, w in enumerate(weights) if w]
        heapq.heapify(queue)
        for _ in range(rest):
            i = queue[0][1]
            allocated[i] += 1
            heapq.heapreplace(queue, rank(i))
    return allocated


def ordered_hops(
    legs: Iterable[tuple[_Key, _Port, _Leg]],
) -> list[tuple[_Key, _Port, _Leg]]:
    """Order choices by peer, then parallel port, retaining input order on ties."""
    return sorted(legs, key=lambda item: item[:2])


def entry_order(
    vertex: _Vertex,
    leg: _Leg,
    advance: Callable[[_Vertex, _Leg], tuple[_Peer, int, _Vertex | None]],
    outgoing: Callable[[_Vertex], Sequence[_Leg]],
    *,
    lsp: tuple[int, ...] = (),
    transit: bool,
) -> tuple[tuple[int, ...], tuple[tuple[_Peer, int], ...], bool]:
    """Order competing entries on a link by LSP and by the unbranched path ahead.

    ``lsp`` has the tail and the position of the LSP among those that its head
    has to it, and is empty for traffic outside LSPs, which comes first. Each step
    gives the peer, link and next forwarding state, or None for the state if
    transmission stops. A tunnel boundary need not be a split. On identical
    routes a local entry precedes an encapsulated transit entry.
    """
    hops = []
    seen = set()
    while True:
        seen.add(vertex)
        peer, link, successor = advance(vertex, leg)
        hops.append((peer, link))
        if successor is None or successor in seen:
            break
        legs = outgoing(successor)
        if len(legs) != 1:
            break
        vertex, leg = successor, legs[0]
    return lsp, tuple(hops), transit


class _Lookup(Protocol[_Item]):
    """A mapping or a sequence of whole numbers."""

    def __getitem__(self, key: _Item, /) -> int: ...


class Step(NamedTuple, Generic[_Vertex, _Line]):
    """Units that one forwarding state puts on a direction."""

    vertex: _Vertex
    successor: _Vertex | None
    """The state that gets them next, or None if the direction cannot be used."""
    edge: _Line
    units: int


class Walk(NamedTuple, Generic[_Vertex, _Line]):
    """The way of one leaf's traffic without any loss of capacity."""

    starts: Collection[_Vertex]
    steps: Sequence[Step[_Vertex, _Line]]
    """In the order of the parts, first those that traffic meets first."""
    part: _Lookup[_Vertex]
    """The number of the part of a state. Only states of one part can meet the
    same traffic again."""


def components_of(
    nodes: Iterable[_Node], succ: Mapping[_Node, Iterable[_Node]]
) -> list[list[_Node]]:
    """Strongly connected components in reverse topological order (Tarjan),
    with an explicit stack so a forwarding chain of any length works."""
    index: dict[_Node, int] = {}
    low: dict[_Node, int] = {}
    on_stack: set[_Node] = set()
    stack: list[_Node] = []
    comps: list[list[_Node]] = []
    counter = 0
    for root in nodes:
        if root in index:
            continue
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        work: list[tuple[_Node, Iterator[_Node]]] = [(root, iter(succ.get(root, ())))]
        while work:
            v, it = work[-1]
            descended = False
            for w in it:
                if w not in index:
                    index[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    work.append((w, iter(succ.get(w, ()))))
                    descended = True
                    break
                if w in on_stack:
                    low[v] = min(low[v], index[w])
            if descended:
                continue
            work.pop()
            if work:
                u = work[-1][0]
                low[u] = min(low[u], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                comps.append(sorted(comp))
    return comps


def loss_groups(
    full: Collection[_Line],
    capacity: _Lookup[_Line],
    walks: Iterable[Walk[_Vertex, _Line]],
    unordered: Iterable[Collection[_Line]] = (),
) -> list[tuple[tuple[_Line, ...], bool]]:
    """The full directions in the order in which traffic comes to them.

    Directions that lose traffic for each other, in a ring, are one group, marked
    True. If the same traffic crosses two directions of one capacity in a row, only
    the first one can lose it, and the other is left out. ``unordered`` has, for
    each leaf whose order of directions is not known, those directions.
    """
    after: dict[_Line, set[_Line | None]] = defaultdict(set)
    before: dict[_Line, set[_Line | None]] = defaultdict(set)
    walks = list(walks)
    unordered = list(unordered)
    for edges in unordered:
        for edge in edges:
            after[edge].add(None)
            before[edge].add(None)
    for walk in walks:
        into: dict[_Vertex | None, list[Step[_Vertex, _Line]]] = defaultdict(list)
        out: dict[_Vertex | None, list[Step[_Vertex, _Line]]] = defaultdict(list)
        for step in walk.steps:
            into[step.successor].append(step)
            out[step.vertex].append(step)
        for v in into.keys() | out.keys():
            alone = (
                v not in walk.starts
                and len(into[v]) == len(out[v]) == 1
                and into[v][0].units == out[v][0].units
            )
            for step in into[v]:
                after[step.edge].add(out[v][0].edge if alone else None)
            for step in out[v]:
                before[step.edge].add(into[v][0].edge if alone else None)
    follows = {
        edge
        for edge in full
        if len(before[edge]) == 1
        and (first := next(iter(before[edge]))) is not None
        and after[first] == {edge}
        and capacity[first] == capacity[edge]
    }
    binding = sorted(set(full) - follows)
    next_: dict[_Line, set[_Line]] = {edge: set() for edge in binding}
    for edges in unordered:
        for edge in next_.keys() & set(edges):
            next_[edge] |= next_.keys() & set(edges)
    for walk in walks:
        last: dict[int, set[_Line]] = defaultdict(set)
        # In a part where traffic can meet a router again, each direction can come
        # before each other one.
        for i, steps in groupby(walk.steps, key=lambda step: walk.part[step.vertex]):
            legs = [
                (None if s.successor is None else walk.part[s.successor], s.edge)
                for s in steps
            ]
            inner = {edge for j, edge in legs if j == i and edge in next_}
            last[i] |= inner
            for past in last[i] if inner else ():
                next_[past] |= inner
            for j, edge in legs:
                if j == i:
                    continue
                if edge in next_:
                    for past in last[i]:
                        next_[past].add(edge)
                    if j is not None:
                        last[j].add(edge)
                elif j is not None:
                    last[j] |= last[i]
    groups = components_of(binding, {e: sorted(later) for e, later in next_.items()})
    return [(tuple(g), len(g) > 1 or g[0] in next_[g[0]]) for g in reversed(groups)]


def route_order(
    head: int, links: Iterable[int], far_end: Callable[[int, int], int]
) -> tuple[tuple[int, int], ...]:
    """Order paths by successive next routers, then parallel links."""
    hops = []
    for link in links:
        head = far_end(link, head)
        hops.append((head, link))
    return tuple(hops)


def tunnel_pairs(
    part: Mapping[int, int],
    external: Iterable[tuple[int, int]],
    endpoints: Mapping[_Mesh, Iterable[int]],
) -> tuple[tuple[_Mesh, int, int], ...]:
    """Ordered controller groups, including idle pairs and currently failed ports.

    ``part`` names the connected part of an AS that a router is in with nothing
    failed. An LSP stays in one part, so two parts with the same AS number have no
    groups between them. Use the original eBGP session endpoints and the demand
    endpoints of each mesh. A failure changes usable paths, never the configured
    list of groups.
    """
    borders = {node for pair in external for node in pair}
    groups = []
    for mesh, ends in endpoints.items():
        members = sorted(borders.union(ends))
        by_part: dict[int, list[int]] = {}
        for node in members:
            by_part.setdefault(part[node], []).append(node)
        groups.extend(
            (mesh, head, tail)
            for head in members
            for tail in by_part[part[head]]
            if head != tail
        )
    return tuple(groups)


__all__ = [
    'Path',
    'announce',
    'Step',
    'Walk',
    'components_of',
    'entry_order',
    'highest_averages',
    'loss_groups',
    'ordered_hops',
    'route_order',
    'select',
    'tunnel_pairs',
]
