"""One wake-up per instant, with no simulator or Model installed."""

from fractions import Fraction

from netlab_sim._changes import Changes


def test_a_completion_can_join_the_current_batch_and_share_a_future_wake():
    wakes = []
    changes = Changes[str](Fraction(3), wakes.append)
    now = Fraction(1, 3)
    changes.work(now)
    changes.fault(now, 2, 'cut', authored=True)
    changes.work(Fraction(3))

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

    wakes = []
    changes = Changes[str](Fraction(2), wakes.append)
    timeline = Timeline()
    changes.offers(timeline)
    batch = changes.take(Fraction(1), lambda at, pending: wakes.append('work'))
    assert batch.offers is timeline
    assert not batch.wakes_work
    changes.offers(timeline, Fraction(1))
    assert wakes == [1]


def test_a_fault_of_no_length_reserves_no_instant():
    wakes = []
    changes = Changes[str](Fraction(5), wakes.append)
    changes.fault(1, 1, 'blink')
    assert wakes == []
    changes.fault(1, 2, 'cut')
    assert wakes == [1, 2]
    batch = changes.take(Fraction(1), None)
    assert [fault for _, _, fault, _ in batch.faults] == ['cut']
