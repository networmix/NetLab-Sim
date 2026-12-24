"""Small independent calendars and simultaneous starts."""

from fractions import Fraction

import pytest

from netlab_sim._admission import (
    Contention,
    Ticket,
    admit,
    opening,
    rank_key,
)


def test_repeating_window_fits_the_whole_task_and_skips_empty_periods():
    assert opening(0, 3600, 0, 3600, 86400) == 0
    assert opening(1, 3600, 0, 3600, 86400) == 86400
    assert opening(86401, 3600, 0, 3600, 86400) == 172800
    assert opening(1, 3600, 0, 3600, None) is None
    assert opening(0, 3601, 0, 3600, 86400) is None
    assert opening(Fraction(3, 2), 1, 1, 2, Fraction(5, 2)) == Fraction(7, 2)


def test_no_arbitrary_winner_at_a_shared_limit_or_gate():
    tickets = [Ticket(i, 0, ()) for i in range(3)]
    running = []
    with pytest.raises(Contention) as e:
        admit(
            tickets,
            lambda i: len(running) >= 2,
            running.append,
            pytest.fail,
            without=lambda i, w: len(set(running) - w) >= 2,
        )
    assert e.value.keys == (0, 1, 2)


def test_ready_time_then_exact_rank_and_skip_rejected():
    # Task 3 was ready first. Task 2 never passes its gate.
    tickets = [
        Ticket(0, 2, (2**60 + 1,)),
        Ticket(1, 2, (2**60,)),
        Ticket(2, 1, (0,)),
        Ticket(3, 1, (1,)),
    ]
    running, waiting = [], {}

    def denied(i):
        if i == 2:
            return 'gate'
        return 'limit' if len(running) >= 2 else None

    admit(
        tickets,
        denied,
        running.append,
        waiting.__setitem__,
        without=lambda key, w: pytest.fail('No tie'),
    )
    assert running == [3, 1]
    assert waiting == {0: 'limit', 2: 'gate'}


def test_missing_order_only_matters_when_both_would_have_started():
    tickets = [Ticket(i, 1, ()) for i in range(2)]
    running, waiting = [], {}
    admit(
        tickets,
        lambda i: 'busy' if i == 0 else None,
        running.append,
        waiting.__setitem__,
        without=lambda key, w: pytest.fail('No tie'),
    )
    assert running == [1]
    assert waiting == {0: 'busy'}


def test_unranked_independent_start_does_not_make_ordered_contention_a_dispute():
    tickets = [Ticket(0, 0, ()), Ticket(1, 0, (1,)), Ticket(2, 0, (2,))]
    running, waiting = [], {}
    admit(
        tickets,
        lambda k: 'busy' if k == 2 and 1 in running else None,
        running.append,
        waiting.__setitem__,
        without=lambda k, w: 'busy' if k == 2 and 1 in set(running) - w else None,
    )
    assert running == [0, 1] and waiting == {2: 'busy'}


def test_rank_compares_values_of_one_kind_and_orders_the_kinds():
    ranks = [('a',), (Fraction(3, 2),), (True,), (2,), (False,), (1.25,)]
    assert sorted(ranks, key=rank_key) == [
        (False,),
        (True,),
        (1.25,),
        (Fraction(3, 2),),
        (2,),
        ('a',),
    ]
    assert rank_key(None) == rank_key(()) == ()


@pytest.mark.parametrize('value', [float('nan'), float('inf'), (1,), b'a'])
def test_rank_refuses_a_value_without_an_order(value):
    with pytest.raises(ValueError, match='invalid rank value'):
        rank_key((value,))
