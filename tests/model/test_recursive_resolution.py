"""Check static forwarding against path enumeration and bound repeated work."""

from collections import defaultdict
from fractions import Fraction
from itertools import permutations
from random import Random

import pytest

from netlab_sim._model import forwarding as fw
from netlab_sim._model import routing as rt
from netlab_sim._model.addressing import AddressFamily
from netlab_sim._model.contracts import STATIC
from tests.model.test_routing import _Ctx

IPV4 = AddressFamily.IPV4
BASE = 0x0A000000
PEER = 0x0B000001
PORTS = ('east', 'west')


def _via(index):
    return rt.Nexthop.via(PORTS[index], PEER + index, IPV4)


def _hosts(graph):
    # Nonnegative targets name host prefixes, -1 and -2 are east and west.
    return tuple(
        rt.Route(
            (BASE + node, 32),
            IPV4,
            STATIC,
            1,
            tuple(
                rt.Nexthop.recursive(BASE + target, IPV4)
                if target >= 0
                else _via(-target - 1)
                for target in targets
            ),
        )
        for node, targets in enumerate(graph)
    )


def _context(rows, ipv6=None):
    rib = rt.rib_apply(rt.RibState.empty(IPV4), add=rows)
    ribs = {IPV4: rib}
    if ipv6 is not None:
        ribs[AddressFamily.IPV6] = ipv6
    neighbors = {(name, PEER + i): i + 21 for i, name in enumerate(PORTS)}
    return rib, _Ctx(ribs, usable=PORTS, neighbors=neighbors)


def _exits(graph, limit, all_required):
    """Walk every simple path from each root without sharing partial answers."""

    def walk(node, visited):
        if node in visited or len(visited) == limit or node >= len(graph):
            return {}
        targets = graph[node]
        result = defaultdict(Fraction)
        for target in targets:
            branch = (
                {PORTS[-target - 1]: Fraction(1)}
                if target < 0
                else walk(target, (*visited, node))
            )
            if all_required and not branch:
                return {}
            for port, share in branch.items():
                result[port] += share / len(targets)
        return result

    # A failed leg loses its share until the final normalization at the root.
    answers = {}
    for node in range(len(graph)):
        exits = walk(node, ())
        if exits:
            total = sum(exits.values())
            answers[node] = {port: share / total for port, share in exits.items()}
    return answers


def _check_routes(rows, fib, outcome, expected):
    assert {(net, plen) for net, plen, _ in fib.entries.items()} == {
        rows[i].prefix for i in expected
    }
    for i, row in enumerate(rows):
        if i not in expected:
            assert rt.row_status(1, outcome, row.key) == (
                'NOT_INSTALLED',
                rt.UNRESOLVED,
            )
            continue
        entry = fib.entries.get(*row.prefix)
        assert entry.action == fw.FORWARD
        assert entry.contributing == (row.key,)
        assert outcome.rows[row.key] == rt.RowOutcome(
            row.key, rt.INSTALLED, group_id=entry.group_id
        )
        hops = fib.group(entry).adjacencies
        assert len(hops) == len(expected[i])
        total = sum(hop.weight for hop in hops)
        assert {hop.interface: Fraction(hop.weight, total) for hop in hops} == expected[
            i
        ]
        for hop in hops:
            index = PORTS.index(hop.interface)
            assert (hop.nexthop, hop.mac, hop.af) == (PEER + index, 21 + index, IPV4)


@pytest.fixture
def uncached(monkeypatch):
    # Also compare dependencies, including failed lookups, against a fresh
    # search. The expected forwarding and statuses come from path enumeration.
    original = rt._Resolver.__init__
    enabled = True

    def init(self, ctx, policy):
        original(self, ctx, policy)
        if not enabled:
            self.memo = None

    def resolve(rib, ctx, policy):
        nonlocal enabled
        enabled = False
        try:
            return rt.resolve_fib(rib, ctx, policy, 1, 1)
        finally:
            enabled = True

    monkeypatch.setattr(rt._Resolver, '__init__', init)
    return resolve


def _check_orders(monkeypatch, uncached, graph, orders, limit, all_required):
    rows = _hosts(graph)
    rib, ctx = _context(rows)
    policy = rt.ResolutionPolicy(max_recursion_depth=limit, all_or_nothing=all_required)
    expected = _exits(graph, limit, all_required)
    for indices in orders:
        order = [rows[i].prefix for i in indices]
        monkeypatch.setattr(
            rt.RibState, 'all_prefixes', lambda self, order=order: order
        )
        fib, outcome = rt.resolve_fib(rib, ctx, policy, 1, 1)
        _check_routes(rows, fib, outcome, expected)
        fresh, statuses = uncached(rib, ctx, policy)
        assert fib.entries.items() == fresh.entries.items()
        assert fib.groups == fresh.groups
        assert outcome == statuses


@pytest.mark.parametrize(
    'graph,limit,all_required',
    [
        ([(1,), (2,), (-1,)], 8, False),
        ([(1,), (2,), (3,), (-2,)], 4, False),
        ([(1,), (2,), (3,), (4,), (-1,)], 3, False),
        ([(2,), (2, -2), (3,), (4,), (-1,), (4,)], 3, False),
        ([(1,), (0,), (3,), (4,), (2,), (0, 2)], 8, False),
        ([(1, -1), (0, 2), (-2,), (4,), (3, -2)], 8, False),
        ([(1, -1), (0, 2), (-2,), (4,), (3, -2)], 8, True),
        ([(1, -2), (2, -1), (3,), (4,), (-1,)], 3, False),
        ([(i + 1,) for i in range(9)] + [(-1,)], 8, False),
    ],
)
def test_static_paths_in_prefix_orders(
    monkeypatch, uncached, graph, limit, all_required
):
    order = tuple(range(len(graph)))
    orders = permutations(order) if len(order) <= 6 else (order, order[::-1])
    _check_orders(monkeypatch, uncached, graph, orders, limit, all_required)


def test_generated_static_paths(monkeypatch, uncached):
    rng = Random(271828)
    for case in range(1000):
        n = rng.randrange(2, 12)
        graph = [
            tuple(rng.sample(range(-2, n + 2), rng.randrange(1, 4))) for _ in range(n)
        ]
        order = tuple(range(n))
        orders = (order, order[::-1], rng.sample(order, n))
        _check_orders(
            monkeypatch, uncached, graph, orders, rng.randrange(1, 10), bool(case % 2)
        )


def test_covering_prefix_rank_and_other_family(monkeypatch):
    def prefix(n, bits=32):
        return BASE + n, bits

    def rec(n):
        return rt.Nexthop.recursive(BASE + n, IPV4)

    ipv6 = AddressFamily.IPV6
    v6 = 1 << 120
    rows = tuple(
        rt.Route(key, IPV4, STATIC, distance, (hop,), distinguisher=(distance,))
        for key, distance, hop in (
            (prefix(0, 24), 1, _via(1)),
            (prefix(0, 28), 1, rec(16)),
            (prefix(16), 1, rec(2)),
            (prefix(17), 1, rec(16)),
            (prefix(16), 2, _via(0)),
            (prefix(18), 1, rt.Nexthop.recursive(v6, ipv6)),
        )
    )
    rib6 = rt.rib_apply(
        rt.RibState.empty(ipv6), add=(rt.Route((v6, 128), ipv6, STATIC, 1, (_via(0),)),)
    )
    rib, ctx = _context(rows, rib6)
    # From 16 the /28 returns to 16, so its lookup falls through to /24.
    # From /28 or 17, the path through 16 reaches the depth limit and
    # uses 16's less preferred direct east exit. 18 resolves through IPv6.
    expected = {
        prefix(0, 24): 'west',
        prefix(0, 28): 'east',
        prefix(16): 'west',
        prefix(17): 'east',
        prefix(18): 'east',
    }
    for order in permutations(expected):
        monkeypatch.setattr(
            rt.RibState, 'all_prefixes', lambda self, order=order: order
        )
        fib, outcome = rt.resolve_fib(
            rib, ctx, rt.ResolutionPolicy(max_recursion_depth=2), 1, 1
        )
        assert {
            (n, plen): fib.group(entry).adjacencies[0].interface
            for n, plen, entry in fib.entries.items()
        } == expected
        assert rt.row_status(1, outcome, rows[2].key) == ('INSTALLED', None)
        assert rt.row_status(1, outcome, rows[4].key) == ('NOT_INSTALLED', rt.SHADOWED)


def _count_expansions(monkeypatch, rows, limit):
    count = 0
    original = rt._Resolver._resolve_prefix

    def counted(self, af, prefix):
        nonlocal count
        count += 1
        return original(self, af, prefix)

    monkeypatch.setattr(rt._Resolver, '_resolve_prefix', counted)
    rib, ctx = _context(rows)
    fib, outcome = rt.resolve_fib(
        rib, ctx, rt.ResolutionPolicy(max_recursion_depth=limit), 1, 1
    )
    return count, fib, outcome


def test_layered_fanout_expansions(monkeypatch):
    # Four routers per layer, nine layers. Only the first layer needs
    # nine prefixes to reach east. All other paths fit within eight.
    graph = [
        tuple(range(start, start + 4)) for start in range(4, 36, 4) for _ in range(4)
    ]
    graph.extend([(-1,)] * 4)
    rows = _hosts(graph)
    count, fib, outcome = _count_expansions(monkeypatch, rows, 8)
    _check_routes(rows, fib, outcome, {i: {'east': 1} for i in range(4, 36)})
    assert 36 <= count <= 288  # 36 prefixes x 8 remaining depths


def test_flat_table_expands_each_prefix_once(monkeypatch):
    rows = tuple(
        rt.Route((i, 32), IPV4, STATIC, 1, (rt.Nexthop.blackhole(),))
        for i in range(10_000)
    )
    count, fib, outcome = _count_expansions(monkeypatch, rows, 8)
    assert count == len(fib.entries.items()) == len(outcome.rows) == 10_000
    for row in rows:
        assert fib.entries.get(*row.prefix).action == fw.DROP_BLACKHOLE
        assert rt.row_status(1, outcome, row.key) == ('INSTALLED', None)


def test_shared_tail_expansions(monkeypatch):
    # The 100 heads are one prefix too far from the exit. A search from
    # the tail itself still installs each of its eight prefixes.
    rows = _hosts([(100,)] * 100 + [(i + 1,) for i in range(100, 107)] + [(-1,)])
    count, fib, outcome = _count_expansions(monkeypatch, rows, 8)
    _check_routes(rows, fib, outcome, {i: {'east': 1} for i in range(100, 108)})
    assert 108 <= count <= 100 + 8 * 8


def test_shared_branch_reuses_only_the_exclusions_it_observed(monkeypatch):
    # From 0, both 1 and 2 reach 3 with 0 excluded. Neither intervening
    # parent matters to 3, so this needs at most four expansions per root.
    # From 1 or 2, the west exit at 0 is reachable through 3.
    graph = [(1, 2, -2), (3,), (3,), (0, -1)]
    rows = _hosts(graph)
    count, fib, outcome = _count_expansions(monkeypatch, rows, 4)
    _check_routes(rows, fib, outcome, _exits(graph, 4, False))
    assert 4 <= count <= 16
