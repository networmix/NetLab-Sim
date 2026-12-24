"""Tests for process interruption."""

import pytest

from netlab_sim._base.core import Environment, Process, Timeout
from netlab_sim._base.exceptions import Interrupt


class TestInterruptWaitingProcess:
    def test_interrupt_a_waiting_process(self):
        env = Environment()
        log = []

        def victim(env):
            try:
                yield Timeout(env, 10)
            except Interrupt as e:
                log.append(('interrupted', env.now, e.cause))

        def attacker(env, target):
            yield Timeout(env, 1)
            target.interrupt('go away')

        v = Process(env, victim(env))
        Process(env, attacker(env, v))
        env.run()
        assert log == [('interrupted', 1, 'go away')]


class TestInterruptCause:
    def test_cause_accessible(self):
        env = Environment()
        causes = []

        def victim(env):
            try:
                yield Timeout(env, 100)
            except Interrupt as e:
                causes.append(e.cause)

        def attacker(env, target):
            yield Timeout(env, 1)
            target.interrupt({'reason': 'test'})

        v = Process(env, victim(env))
        Process(env, attacker(env, v))
        env.run()
        assert causes == [{'reason': 'test'}]

    def test_cause_default_is_none(self):
        env = Environment()
        causes = []

        def victim(env):
            try:
                yield Timeout(env, 100)
            except Interrupt as e:
                causes.append(e.cause)

        def attacker(env, target):
            yield Timeout(env, 1)
            target.interrupt()

        v = Process(env, victim(env))
        Process(env, attacker(env, v))
        env.run()
        assert causes == [None]


class TestInterruptDeadProcess:
    def test_interrupt_dead_process_raises(self):
        env = Environment()

        def short_lived(env):
            yield Timeout(env, 1)

        p = Process(env, short_lived(env))
        env.run()
        with pytest.raises(RuntimeError, match='terminated'):
            p.interrupt('too late')


class TestSelfInterrupt:
    def test_self_interrupt_raises(self):
        env = Environment()

        def proc(env):
            myself = env.active_process
            myself.interrupt('self')
            yield Timeout(env, 1)

        Process(env, proc(env))
        with pytest.raises(RuntimeError, match='not allowed to interrupt itself'):
            env.run()


class TestConcurrentInterrupts:
    def test_first_handled_second_ignored_if_process_dies(self):
        """If two _Interruption events are scheduled before either is
        processed, the second is silently ignored because the victim is
        already dead when the second _Interruption callback fires."""
        env = Environment()
        log = []

        def victim(env):
            try:
                yield Timeout(env, 100)
            except Interrupt as e:
                log.append(e.cause)
                return  # Process dies

        def attacker(env, target):
            """Schedule both interrupts in a single process so they are
            both queued before either is processed."""
            yield Timeout(env, 1)
            target.interrupt('first')
            target.interrupt('second')

        v = Process(env, victim(env))
        Process(env, attacker(env, v))
        env.run()
        # Only "first" is delivered; "second" is silently dropped by
        # _Interruption._interrupt because the victim is already dead.
        assert log == ['first']


class TestDefusedInterrupt:
    def test_defused_interrupt(self):
        """If an interrupt event is defused, it should not propagate."""
        env = Environment()
        log = []

        def victim(env):
            try:
                yield Timeout(env, 100)
            except Interrupt as e:
                log.append(e.cause)
                yield Timeout(env, 1)
                log.append('continued')

        def attacker(env, target):
            yield Timeout(env, 1)
            target.interrupt('hey')

        v = Process(env, victim(env))
        Process(env, attacker(env, v))
        env.run()
        assert 'hey' in log
        assert 'continued' in log
