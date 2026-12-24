"""One wake-up per instant, with no simulator or Model installed."""

from fractions import Fraction

from netlab_sim._base.core import Environment
from netlab_sim._changes import Changes


def calendar(horizon):
    """A calendar on its own clock, with the instants it asked for."""
    env, wakes = Environment(), []

    def reserve(instant):
        wakes.append(instant)
        return env.call_at(instant, lambda: None)

    return env, Changes[str](Fraction(horizon), reserve), wakes


def test_a_completion_can_join_the_current_batch_and_share_a_future_wake():
    _, changes, wakes = calendar(3)
    now = Fraction(1, 3)
    changes.work('a', now)
    changes.fault(now, 2, 'cut', authored=True)
    changes.work('b', Fraction(3))

    def finish(at, pending):
        assert at == now
        assert pending.faults == [('start', 1, 'cut', (now, 2))]
        changes.fault(at, 2, 'update')
        pending.faults.append(('start', -1, 'version', None))

    batch = changes.take(now, finish)
    assert batch.wakes_work
    assert batch.faults == [
        ('start', 1, 'cut', (now, 2)),
        ('start', 2, 'update', None),
        ('start', -1, 'version', None),
    ]
    assert wakes == [now, 2]
    repair = changes.take(Fraction(2), None)
    assert repair.wakes_work
    assert repair.faults == [('end', 1, 'cut', (now, 2)), ('end', 2, 'update', None)]


def test_a_demand_step_alone_leaves_work_asleep():
    class Timeline:
        def next_change(self, after):
            return after + 1

    _, changes, wakes = calendar(2)
    timeline = Timeline()
    changes.offers(timeline)
    batch = changes.take(Fraction(1), lambda at, pending: wakes.append('work'))
    assert batch.offers is timeline
    assert not batch.wakes_work
    changes.offers(timeline, Fraction(1))
    assert wakes == [1]


def test_a_fault_of_no_length_reserves_no_instant():
    _, changes, wakes = calendar(5)
    changes.fault(1, 1, 'blink')
    assert wakes == []
    changes.fault(1, 2, 'cut')
    assert wakes == [1, 2]
    batch = changes.take(Fraction(1), None)
    assert [fault for _, _, fault, _ in batch.faults] == ['cut']


def test_a_source_has_one_deadline_and_gives_back_the_one_it_replaces():
    env, changes, _ = calendar(9)
    changes.work('a', Fraction(6))
    changes.work('a', Fraction(4))
    assert env.peek() == 4
    changes.work('b', Fraction(4))
    changes.work('a', None)
    assert env.peek() == 4  # b still needs it
    changes.work('b', None)
    env.run()
    assert env.now == 0


def test_a_replaced_deadline_leaves_the_other_inputs_of_its_instant():
    class Timeline:
        def next_change(self, after):
            return 3

    env, changes, wakes = calendar(9)
    changes.work('a', Fraction(3))
    changes.offers(Timeline())
    changes.work('a', Fraction(5))
    assert wakes == [3, 5] and env.peek() == 3
    batch = changes.take(Fraction(3), None)
    assert batch.offers is not None and not batch.wakes_work

    changes.work('a', Fraction(4))
    changes.fault(4, 6, 'cut')
    changes.work('a', None)
    assert changes.take(Fraction(4), None).faults == [('start', 1, 'cut', None)]


def test_a_deadline_that_came_can_be_set_again_while_its_batch_is_open():
    env, changes, wakes = calendar(9)
    changes.work('a', Fraction(1))
    batch = changes.take(Fraction(1), lambda at, batch: changes.work('a', Fraction(2)))
    assert batch.wakes_work
    changes.work('a', Fraction(7))
    assert wakes == [1, 2, 7]
    env.run(until=5)
    assert env.peek() == 7
