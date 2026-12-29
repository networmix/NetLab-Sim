"""Path decisions and splitting need neither Model nor an event clock."""

from fractions import Fraction

import pytest

from netlab_sim._agents.bgp import BgpConfig
from netlab_sim.bgp import (
    Path,
    Step,
    Walk,
    announce,
    entry_order,
    highest_averages,
    loss_groups,
    ordered_hops,
    route_order,
    select,
    tunnel_pairs,
)


def test_a_drained_path_still_carries_traffic_but_loses_the_export_tie():
    paths = [
        ('loop', Path((1,)), 0),
        ('drained', Path((99, 2), next_hop=6), 7),
        ('equal', Path((4, 2), next_hop=5), 7),
        ('far', Path((3, 2), next_hop=4), 8),
    ]
    assert select(paths, 1, 99, True) == [paths[2][:2], paths[1][:2]]
    assert select(paths, 1, 99, False) == [paths[2][:2]]
    assert select(paths[:1], 1, 99, True) == []
    best = paths[2][1]
    assert announce(best, 1, 99, 2, 10) is None
    assert announce(best, 1, 99, 2, None) == Path((1, 1, 1, 4, 2))
    assert announce(Path((4, 2)), 1, 99, 1, 10) == Path((99, 4, 2), next_hop=10)


def test_a_router_accepts_its_own_as_number_up_to_its_limit():
    # Copies count one by one, next to each other or not, from both kinds of peer.
    once, thrice = Path((2, 1)), Path((1, 1, 2, 1), next_hop=6)
    paths = [('out', once, 0), ('in', thrice, 7)]
    assert select(paths, 1, 99, True) == []
    assert select(paths, 1, 99, True, 1) == [('out', once)]
    assert select(paths[1:], 1, 99, True, 2) == []
    assert select(paths[1:], 1, 99, True, 3) == [('in', thrice)]
    # The number of a drain is not the number of the router.
    assert select([('in', Path((99, 2)), 0)], 1, 99, True)


@pytest.mark.parametrize('limit', [-1, 1.0, True, None])
def test_the_limit_for_the_own_as_number_is_a_whole_number(limit):
    with pytest.raises(ValueError, match='allowas_in must be a whole number'):
        BgpConfig(asn=1, loopback=1, allowas_in=limit)


def test_an_own_only_router_keeps_routes_of_other_ases_inside():
    learned, own = Path((4, 2)), Path(next_hop=6)
    assert announce(learned, 1, 99, 1, None, own_only=True) is None
    assert announce(own, 1, 99, 1, None, own_only=True) == Path((1, 1))
    inside = announce(learned, 1, 99, 1, 10, own_only=True)
    assert inside == Path((99, 4, 2), next_hop=10)


def test_tunnel_ties_follow_routers_before_links():
    ends = {(7, 0): 1, (3, 0): 2, (9, 1): 3, (5, 2): 3}
    paths = sorted(
        [(3, 5), (7, 9)], key=lambda p: route_order(0, p, lambda e, n: ends[e, n])
    )
    assert paths == [(7, 9), (3, 5)]
    assert highest_averages(5, [Fraction(1, 2)] * 2) == [3, 2]
    assert highest_averages(5, [1, 1, 1]) == [2, 2, 1]


def test_the_controller_reads_idle_border_pairs_in_both_directions():
    asn = {0: 1, 1: 2, 2: 1, 3: 1, 4: 2, 5: 1}
    assert tunnel_pairs(asn, [(0, 1), (2, 4), (0, 1)], {'m': [3]}) == (
        ('m', 0, 2),
        ('m', 0, 3),
        ('m', 1, 4),
        ('m', 2, 0),
        ('m', 2, 3),
        ('m', 3, 0),
        ('m', 3, 2),
        ('m', 4, 1),
    )


def test_equal_shares_follow_peer_then_port_and_keep_stable_ties():
    assert ordered_hops([(1, 0, 'a'), (0, 3, 'b'), (0, 2, 'd'), (0, 2, 'c')]) == [
        (0, 2, 'd'),
        (0, 2, 'c'),
        (0, 3, 'b'),
        (1, 0, 'a'),
    ]


def test_entries_follow_a_single_continuation_until_a_split_block_or_loop():
    links = {1: (2, 10, 2), 2: (3, 11, 3), 3: (2, 12, 2), 4: (4, 13, None)}

    def route(choices, transit=False, lsp=()):
        return entry_order(
            1,
            1,
            lambda node, leg: links[leg],
            lambda node: choices[node],
            lsp=lsp,
            transit=transit,
        )

    assert route({2: [2, 4]})[1] == ((2, 10),)
    assert route({2: [2], 3: [3]})[1] == ((2, 10), (3, 11), (2, 12))
    assert route({2: [4]})[1] == ((2, 10), (4, 13))
    assert route({2: [4]}) < route({2: [4]}, True)
    # An LSP goes by its tail and number, whatever way it takes.
    assert route({2: [4]}, True) < route({2: [2, 4]}, lsp=(7, 0))
    assert route({2: [4]}, lsp=(7, 0)) < route({2: [2, 4]}, lsp=(7, 1))


def steps(*rows):
    """The walk of 8 units over (router, next router, direction) in order."""
    part = {node: i for i, node in enumerate(dict.fromkeys(row[0] for row in rows))}
    part.setdefault(rows[-1][1], len(part))
    return Walk({rows[0][0]}, tuple(Step(a, b, e, 8) for a, b, e in rows), part)


def test_full_links_settle_in_the_order_of_the_traffic_and_a_ring_together():
    capacity = {1: 4, 2: 4, 3: 5, 4: 5, 5: 5}
    line = steps(('a', 'b', 3), ('b', 'c', 1), ('c', 'd', 2))
    # 2 has the traffic and the capacity of 1, so it loses nothing.
    assert loss_groups([1, 2, 3], capacity, [line]) == [((3,), False), ((1,), False)]
    there = steps(('a', 'b', 3), ('b', 'c', 4), ('c', 'd', 5))
    back = steps(('c', 'd', 5), ('d', 'a', 1), ('a', 'b', 3))
    assert [
        (sorted(g), ring) for g, ring in loss_groups([3, 5], capacity, [there, back])
    ] == [([3, 5], True)]
    assert loss_groups([1, 3], capacity, [], [{1, 3}]) in (
        [((1, 3), True)],
        [((3, 1), True)],
    )
