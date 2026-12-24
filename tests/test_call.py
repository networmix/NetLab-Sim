"""Tests for calls at an exact time and their cancellation."""

import pytest

from netlab_sim._base.core import (
    DEFERRED,
    NORMAL,
    URGENT,
    AllOf,
    AnyOf,
    Environment,
    Event,
    Infinity,
    Process,
    Timeout,
)


def test_calls_run_at_their_exact_time_by_priority_and_then_by_order():
    env = Environment()
    ran = []

    def call(time, name, *priority):
        return env.call_at(time, lambda: ran.append((env.now, name)), *priority)

    target = 0.1 + 0.2
    call(target, 'deferred', DEFERRED)
    call(target, 'first')
    Timeout(env, target).callbacks.append(lambda _: ran.append((env.now, 'timeout')))
    call(target, 'second', NORMAL)
    call(target, 'urgent', URGENT)
    call(0, 'now')
    env.run()
    assert ran == [
        (0, 'now'),
        *((target, n) for n in ('urgent', 'first', 'timeout', 'second', 'deferred')),
    ]


def test_cancelling_one_deadline_leaves_the_others_at_the_same_instant():
    env = Environment()
    ran = []
    calls = [env.call_at(3, lambda i=i: ran.append(i)) for i in range(3)]
    calls[1].cancel()
    calls[1].cancel()
    env.run()
    assert (ran, env.now) == ([0, 2], 3)
    calls[0].cancel()
    env.call_at(4, lambda: ran.append('later'))
    assert env.peek() == 4


def test_a_cancelled_call_is_not_dispatched_and_does_not_move_the_clock():
    env = Environment()
    early = env.call_at(1, lambda: pytest.fail('cancelled'), URGENT)
    env.call_at(2, lambda: None, DEFERRED)
    last = env.call_at(9, lambda: pytest.fail('cancelled'))
    early.cancel()
    last.cancel()
    assert (env.peek(), env.peek_priority()) == (2, DEFERRED)
    env.step()
    assert env.now == 2
    assert (env.peek(), env.peek_priority()) == (Infinity, None)
    env.run()
    assert env.now == 2


def test_a_call_can_cancel_another_one_of_the_same_instant():
    env = Environment()
    ran = []

    def first():
        ran.append('first')
        second.cancel()

    env.call_at(1, first)
    second = env.call_at(1, lambda: ran.append('second'))
    env.call_at(1, lambda: ran.append('third'))
    env.run()
    assert ran == ['first', 'third']


def test_cancelled_calls_leave_the_queue_while_it_runs():
    env = Environment()
    ran, sizes = [], []
    late = [env.call_at(1000 + i, lambda: None) for i in range(200)]

    def cancel():
        ran.append(env.now)
        for call in late:
            call.cancel()
        sizes.append(len(env._queue))

    env.call_at(1, cancel)
    for time in (4, 2, 3):
        env.call_at(time, lambda: ran.append(env.now))
    env.run()
    assert ran == [1, 2, 3, 4]
    assert sizes[0] <= 64
    assert env.now == 4


@pytest.mark.parametrize('time', [4, Infinity, float('nan')])
def test_a_call_needs_a_finite_time_that_is_not_past(time):
    env = Environment(initial_time=5)
    with pytest.raises(ValueError, match='cannot schedule a call'):
        env.call_at(time, lambda: None)
    assert env.peek() == Infinity


@pytest.mark.parametrize('cancelled', [False, True])
def test_nothing_can_wait_for_a_call(cancelled):
    env = Environment()
    call = env.call_at(10, lambda: None)
    if cancelled:
        call.cancel()
    assert not isinstance(call, Event)
    for condition in (AnyOf, AllOf):
        with pytest.raises(AttributeError):
            condition(env, [Timeout(env, 1), call])

    def wait():
        yield call

    Process(env, wait())
    with pytest.raises(RuntimeError, match='Invalid yield value'):
        env.run()
