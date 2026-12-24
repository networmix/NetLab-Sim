"""Tests for Timeout events."""

import pytest

from netlab_sim._base.core import Environment, Infinity, Process, Timeout


class TestTimeoutBasic:
    def test_basic_delay(self):
        env = Environment()
        evt = Timeout(env, 5)
        env.run()
        assert env.now == 5
        assert evt.processed

    def test_timeout_value(self):
        env = Environment()

        def proc(env):
            val = yield Timeout(env, 3, value='result')
            assert val == 'result'

        Process(env, proc(env))
        env.run()
        assert env.now == 3

    def test_zero_delay(self):
        env = Environment()
        evt = Timeout(env, 0)
        env.run()
        assert env.now == 0
        assert evt.processed
        assert evt.ok

    def test_negative_delay_raises(self):
        env = Environment()
        with pytest.raises(ValueError, match='non-negative'):
            Timeout(env, -1)

    def test_nan_delay_raises(self):
        """NaN compares false with everything and would corrupt heap order."""
        env = Environment()
        with pytest.raises(ValueError, match='non-negative'):
            Timeout(env, float('nan'))

    def test_infinite_delay_is_allowed(self):
        env = Environment()
        evt = Timeout(env, Infinity)
        assert env.peek() == Infinity
        assert not evt.processed

    def test_timeout_default_value_is_none(self):
        env = Environment()

        def proc(env):
            val = yield Timeout(env, 1)
            assert val is None

        Process(env, proc(env))
        env.run()

    def test_multiple_timeouts_ordering(self):
        env = Environment()
        order = []

        def p1(env):
            yield Timeout(env, 5)
            order.append('p1')

        def p2(env):
            yield Timeout(env, 3)
            order.append('p2')

        Process(env, p1(env))
        Process(env, p2(env))
        env.run()
        assert order == ['p2', 'p1']
