"""Integration tests: multi-process interactions and complex scenarios."""

from netlab_sim._base.core import Environment, Process, Timeout
from netlab_sim._base.exceptions import Interrupt
from netlab_sim._base.resources import PreemptiveResource, Resource, Store


class TestProducerConsumerThroughStore:
    def test_multi_process_producer_consumer(self):
        env = Environment()
        store = Store(env)
        produced = []
        consumed = []

        def producer(env, name, items):
            for item in items:
                yield Timeout(env, 1)
                yield store.put(f'{name}:{item}')
                produced.append(f'{name}:{item}')

        def consumer(env, name, count):
            for _ in range(count):
                item = yield store.get()
                consumed.append((name, item))
                yield Timeout(env, 2)

        Process(env, producer(env, 'P1', [1, 2, 3]))
        Process(env, producer(env, 'P2', [4, 5, 6]))
        Process(env, consumer(env, 'C1', 3))
        Process(env, consumer(env, 'C2', 3))
        env.run()

        assert len(produced) == 6
        assert len(consumed) == 6
        # All produced items should be consumed
        produced_set = set(produced)
        consumed_items = {item for _, item in consumed}
        assert produced_set == consumed_items


class TestComplexSynchronization:
    def test_allof_anyof_sync(self):
        env = Environment()
        log = []

        def task(env, name, duration):
            yield Timeout(env, duration)
            log.append((name, env.now))
            return name

        def coordinator(env):
            t1 = Process(env, task(env, 'fast', 2))
            t2 = Process(env, task(env, 'medium', 5))
            t3 = Process(env, task(env, 'slow', 10))

            # Wait for any one to finish
            yield t1 | t2 | t3
            log.append(('any_done', env.now))

            # Wait for all to finish
            yield t1 & t2 & t3
            log.append(('all_done', env.now))

        Process(env, coordinator(env))
        env.run()

        assert ('any_done', 2) in log
        assert ('all_done', 10) in log


class TestInterruptDuringResourceWait:
    def test_interrupt_while_waiting_for_resource(self):
        env = Environment()
        res = Resource(env, capacity=1)
        log = []

        def holder(env):
            req = res.request()
            yield req
            log.append(('holder_acquired', env.now))
            yield Timeout(env, 100)
            res.release(req)

        def waiter(env):
            req = res.request()
            try:
                yield req
                log.append(('waiter_acquired', env.now))
            except Interrupt as e:
                log.append(('waiter_interrupted', env.now, e.cause))
                req.cancel()

        def interrupter(env, target):
            yield Timeout(env, 5)
            target.interrupt('abort')

        Process(env, holder(env))
        w = Process(env, waiter(env))
        Process(env, interrupter(env, w))
        env.run(until=20)

        assert ('holder_acquired', 0) in log
        assert ('waiter_interrupted', 5, 'abort') in log
        assert ('waiter_acquired', 5) not in log


class TestProcessWaitingForProcess:
    def test_yield_process_gets_return_value(self):
        env = Environment()
        results = []

        def child1(env):
            yield Timeout(env, 3)
            return 'child1_done'

        def child2(env):
            yield Timeout(env, 5)
            return 'child2_done'

        def parent(env):
            p1 = Process(env, child1(env))
            p2 = Process(env, child2(env))

            r1 = yield p1
            results.append((r1, env.now))

            r2 = yield p2
            results.append((r2, env.now))

        Process(env, parent(env))
        env.run()

        assert results == [('child1_done', 3), ('child2_done', 5)]


class TestPipelineProcessing:
    def test_multi_stage_pipeline(self):
        env = Environment()
        stage1_out = Store(env)
        stage2_out = Store(env)
        final_results = []

        def stage1(env):
            for i in range(5):
                yield Timeout(env, 1)
                yield stage1_out.put(i * 10)

        def stage2(env):
            for _ in range(5):
                item = yield stage1_out.get()
                yield Timeout(env, 2)
                yield stage2_out.put(item + 1)

        def collector(env):
            for _ in range(5):
                item = yield stage2_out.get()
                final_results.append(item)

        Process(env, stage1(env))
        Process(env, stage2(env))
        Process(env, collector(env))
        env.run()

        assert final_results == [1, 11, 21, 31, 41]


class TestResourcePreemptionChain:
    def test_preemption_chain(self):
        env = Environment()
        res = PreemptiveResource(env, capacity=1)
        log = []

        def user(env, name, priority, duration):
            req = res.request(priority=priority)
            try:
                yield req
                log.append((name, 'start', env.now))
                yield Timeout(env, duration)
                log.append((name, 'finish', env.now))
            except Interrupt:
                log.append((name, 'preempted', env.now))
            finally:
                res.release(req)

        # Low priority starts first
        Process(env, user(env, 'low', 10, 100))
        # Medium arrives, preempts low
        Process(env, user(env, 'med', 5, 50))
        # High arrives, preempts medium
        Process(env, user(env, 'high', 1, 5))

        env.run()

        assert ('low', 'preempted', 0) in log
        assert ('med', 'preempted', 0) in log
        assert ('high', 'start', 0) in log
        assert ('high', 'finish', 5) in log
