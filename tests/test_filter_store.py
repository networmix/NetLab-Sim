"""Tests for FilterStore resource."""

from netlab_sim._base.core import Environment, Process, Timeout
from netlab_sim._base.resources import FilterStore


class TestFilteredGet:
    def test_filter_matches(self):
        env = Environment()
        store = FilterStore(env)
        results = []

        def producer(env):
            yield store.put({'type': 'apple', 'weight': 1})
            yield store.put({'type': 'banana', 'weight': 2})
            yield store.put({'type': 'apple', 'weight': 3})

        def consumer(env):
            yield Timeout(env, 1)
            item = yield store.get(filter=lambda x: x['type'] == 'banana')
            results.append(item)

        Process(env, producer(env))
        Process(env, consumer(env))
        env.run()
        assert results == [{'type': 'banana', 'weight': 2}]


class TestFilterNoMatchKeepsWaiting:
    def test_no_match_waits(self):
        env = Environment()
        store = FilterStore(env)
        results = []

        def producer(env):
            yield store.put('apple')
            yield Timeout(env, 5)
            yield store.put('banana')

        def consumer(env):
            item = yield store.get(filter=lambda x: x == 'banana')
            results.append((item, env.now))

        Process(env, producer(env))
        Process(env, consumer(env))
        env.run()
        assert results == [('banana', 5)]


class TestFilterStoreOutOfOrder:
    def test_out_of_order_service(self):
        """A later get request whose filter matches should be served before
        an earlier request that doesn't match yet."""
        env = Environment()
        store = FilterStore(env)
        log = []

        def producer(env):
            yield store.put('red')
            yield Timeout(env, 5)
            yield store.put('blue')

        def consumer_blue(env):
            item = yield store.get(filter=lambda x: x == 'blue')
            log.append(('blue_consumer', env.now, item))

        def consumer_red(env):
            item = yield store.get(filter=lambda x: x == 'red')
            log.append(('red_consumer', env.now, item))

        Process(env, producer(env))
        # blue consumer registers first but red item arrives first
        Process(env, consumer_blue(env))
        Process(env, consumer_red(env))
        env.run()
        # Red consumer gets served first (at time 0) even though blue consumer started first
        assert ('red_consumer', 0, 'red') in log
        assert ('blue_consumer', 5, 'blue') in log
