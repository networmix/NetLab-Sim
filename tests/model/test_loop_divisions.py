"""Check the capacity rule against enumeration on a small cyclic FIB."""

from fractions import Fraction
from itertools import product

import pytest

from netlab_sim._model import forwarding as fw
from netlab_sim._model.flows import (
    AmbiguousLoopShares,
    _check_loop_divisions,
    _Edge,
    _PacketState,
    _Plan,
    walk_class,
)


def fib(return_weight):
    packet = _PacketState(4, False, 0, 0, 0, ())
    names = ('S', 'A', 'B', 'C', 'T')

    def leg(edge, target, weight=1):
        return _Edge(edge, names[target], Fraction(weight), None, 100, packet)

    return _Plan(
        tuple((name, packet) for name in names),
        (
            ('forward', None, [leg(0, 1, 4), leg(1, 2, 3)], []),
            ('forward', None, [leg(2, 2)], []),
            ('forward', None, [leg(3, 3)], []),
            (
                'forward',
                None,
                [leg(4, 1, return_weight), leg(5, 4, 5), leg(6, 4, 3)],
                [],
            ),
            (fw.DELIVER, None, [], []),
        ),
        ((1, 2), (2,), (3,), (1, 4, 4), ()),
        (((0,), False), ((1, 2, 3), True), ((4,), False)),
        (0, 1, 1, 1, 2),
        {'S': 0},
        names,
        False,
        ((),) * len(names),
        False,
        {},
    )


def divide(count, weights):
    """Allocate one unit at a time by exact quotient, in next-hop order."""
    shares = [0] * len(weights)
    for _ in range(count):
        leg = max(
            range(len(weights)), key=lambda i: Fraction(weights[i], shares[i] + 1)
        )
        shares[leg] += 1
    return shares


def divisions(a, b, capacity):
    passing = min(a + b, capacity)
    for first in range(a + 1):
        second = passing - first
        if 0 <= second <= b:
            yield first, second


def outcomes(offered, narrow, allow_return, weight):
    via_a, direct = divide(offered, (4, 3))
    for a, b in divisions(via_a, direct, narrow):
        loop_a, left_a, right_a = divide(a, (weight, 5, 3))
        loop_b, left_b, right_b = divide(b, (weight, 5, 3))
        for return_a, return_b in divisions(loop_a, loop_b, allow_return):
            loss = (
                (fw.CONGESTION, 'edge:3', offered - a - b),
                (fw.CONGESTION, 'edge:4', loop_a + loop_b - return_a - return_b),
                (fw.LOOP, 'edge:4', return_a),
                (fw.LOOP, 'edge:2', return_b),
            )
            left, right = left_a + left_b, right_a + right_b
            arrival = (
                via_a,
                direct,
                via_a + return_b,
                offered,
                loop_a + loop_b,
                left,
                right,
            )
            passing = (
                via_a,
                direct,
                via_a + return_b,
                a + b,
                return_a + return_b,
                left,
                right,
            )
            yield (
                left + right,
                tuple(sorted(row for row in loss if row[-1])),
                tuple((i, count) for i, count in enumerate(arrival) if count),
                tuple((i, count) for i, count in enumerate(passing) if count),
            )


@pytest.mark.parametrize('weight', (1, 2, 4, 7))
def test_every_small_division_matches_exhaustive_oracle(weight):
    plan = fib(weight)
    sources = {'S': Fraction(1)}
    agreed = differed = 0
    for offer, tail in product(range(2, 8), (1, 2, 4)):
        for narrow in range(1, offer + 1):
            allowed = {3: {None: narrow}, 4: {None: tail}}
            expected = set(outcomes(offer, narrow, tail, weight))
            if len(expected) > 1:
                differed += 1
                with pytest.raises(AmbiguousLoopShares, match='different results'):
                    _check_loop_divisions(plan, sources, offer, allowed, 'd', None)
            else:
                agreed += 1
                _check_loop_divisions(plan, sources, offer, allowed, 'd', None)
                row = walk_class(plan, sources, units=offer, allowances=allowed)
                assert (row.delivered, row.drops, row.edges, row.carried) in expected
    assert agreed and differed


def test_reports_when_the_division_search_exceeds_its_budget():
    with pytest.raises(AmbiguousLoopShares, match='1024 walks') as caught:
        _check_loop_divisions(
            fib(1), {'S': Fraction(1)}, 10000, {3: {None: 5000}}, 'd', None
        )
    assert caught.value.budget == 1024
