"""State-based monitors use exact observation instants and separate drain lifetimes."""

from fractions import Fraction

from netlab_sim._runtime.health import HealthClock


def test_change_of_boundary_keeps_the_clock_and_repair_wins_a_tie():
    clock = HealthClock()
    clock.observe(0, (0,))
    clock.observe(3, (0, 1))
    clock.observe(4, (1,))
    assert clock.deadline(5, 0) == 5
    clock.observe(5, ())
    assert clock.deadline(5, 0) is None
    clock.observe(6, (1,))
    assert clock.deadline(5, 0) == 11


def test_phases_start_at_admission_and_hold_needs_continuous_recovery():
    clock = HealthClock()
    clock.observe(0, (0,))
    assert clock.deadline(30, 2) == 30
    clock.start(40)
    assert clock.deadline(30, 2, 270) == 310
    clock.observe(309, ())
    assert clock.deadline(30, 2, 270) == 311
    clock.observe(310, (0,))
    assert clock.deadline(30, 2, 270) == 310
    clock.observe(311, ())
    clock.observe(312, ())
    assert clock.deadline(30, 2) == 313
    clock.release()
    assert clock.deadline(30, 2) is None


def test_fractional_clock_and_zero_delay():
    clock = HealthClock()
    clock.observe(Fraction(1, 3), (0,))
    assert clock.deadline(0, 0) == Fraction(1, 3)
    assert clock.deadline(Fraction(1, 6), 0) == Fraction(1, 2)
    clock.start(Fraction(1, 2))
    assert clock.deadline(0, 0) is None
    clock.observe(1, ())
    assert clock.deadline(0, 0) == 1
