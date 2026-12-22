"""The interval collector uses the Sim report and exact offsets."""

from fractions import Fraction
from types import SimpleNamespace
from weakref import ref

from netlab_sim._loads import LoadCollector

SCOPE = ('domain', 'net')
AB = ('A-B', 'A', 'B')
BA = ('A-B', 'B', 'A')
EDGES = ((0, AB, 3), (1, BA, 3))


def report(carried=(3, 0), capacity=(6, 6), drops=()):
    return SimpleNamespace(
        carried=carried,
        capacity=capacity,
        demands={'d': SimpleNamespace(drops=drops)},
    )


def collector(keys=(AB, BA), **options):
    return LoadCollector(SCOPE, keys, options.pop('studies', 1), Fraction(1), **options)


def test_loads_merge_only_when_load_and_capacity_are_equal():
    other = ('parallel', 'A', 'B')
    loads = LoadCollector(SCOPE, (BA, AB), 1, Fraction(1, 2))
    loads.start_run()
    edges = (*EDGES, (2, other, 3))
    loads.measure(0, 0, iter(()), report())
    loads.measure(0, 1, iter(edges), report((3, 0), (6, 6)))
    loads.measure(1, 2, iter(reversed(edges)), report((3, 0), (6, 6)))
    loads.measure(2, 3, iter(edges), report((3, 0), (4, 6)))
    loads.measure(3, 4, iter(edges), report((1, 0), (4, 6)))
    assert loads.finish() == (
        (
            (
                ((0, 4, 0, 3),),
                (
                    (0, 2, Fraction(3, 2), 3),
                    (2, 3, Fraction(3, 2), 2),
                    (3, 4, Fraction(1, 2), 2),
                ),
            ),
            (),
            {},
        ),
    )


def test_loads_mask_only_the_side_configured_absent():
    loads = collector()
    loads.start_run()
    edges = ((0, AB, 2), (1, BA, 2))
    loads.measure(0, 5, edges, report((0, 4), (6, 6)))
    loads.measure(5, 6, edges, report((0, 0), (0, 0)))
    loads.measure(6, 8, edges, report((0, 0), (6, 6)))
    assert loads.finish() == (
        ((((0, 8, 0, 0),), ((0, 5, 4, 6), (5, 6, 0, 0), (6, 8, 0, 6))), (), {}),
    )


def test_loop_marks_are_scope_wide_even_on_an_empty_roster():
    loads = collector(())
    loads.start_run()
    loads.measure(0, 1, EDGES, report(drops=(('LOOP', 'A', 1),)))
    loads.measure(1, 2, EDGES, report(drops=(('LOOP', 'B', 2),)))
    loads.measure(2, 3, EDGES, report(drops=(('LOOP', 'A', 0), ('other', 'B', 2))))
    loads.measure(3, 4, EDGES, report(drops=(('LOOP', 'C', 1),)))
    assert loads.finish() == (((), ((0, 2), (3, 4)), {}),)


def test_uncovered_runs_keep_empty_series_and_roster_order():
    loads = collector()
    loads.start_run()
    loads.start_run()
    loads.measure(0, 1, EDGES, report())
    loads.start_run()
    assert loads.finish() == (
        (((), ()), (), {}),
        ((((0, 1, 3, 6),), ((0, 1, 0, 6),)), (), {}),
        (((), ()), (), {}),
    )


def test_roster_and_run_service_fields_are_charged_at_their_boundaries():
    one_study = collector().size
    loads = collector(studies=2, limit=one_study * 2)
    assert loads.size == one_study * 2
    assert not loads.exceeded
    loads.start_run()
    assert loads.exceeded and loads.finish() is None

    loads = collector(studies=2, limit=one_study * 2 - 1)
    assert loads.exceeded
    loads.start_run()
    assert loads.finish() is None


def test_last_interval_at_the_limit_and_the_first_that_exceeds_it():
    def fill(loads):
        loads.start_run()
        loads.measure(0, 10, EDGES, report())
        loads.start_run()
        loads.measure(0, 10, EDGES, report())
        loads.measure(10, 20, EDGES, report((1, 0)))
        return loads

    control = fill(collector())
    exact = fill(collector(limit=control.size))
    assert not exact.exceeded
    assert exact.finish() == control.finish()
    overflow = fill(collector(limit=control.size - 1))
    assert overflow.exceeded and overflow.finish() is None


def test_overflow_releases_earlier_and_active_runs_without_consuming_more_edges():
    class Offset(Fraction):
        __slots__ = ('__weakref__',)

    calibration = collector()
    calibration.start_run()
    calibration.measure(0, 1, EDGES, report())
    calibration.start_run()
    calibration.measure(0, 1, EDGES, report())
    loads = collector(limit=calibration.size)

    earlier, active = Offset(1), Offset(1)
    earlier_ref, active_ref = ref(earlier), ref(active)
    loads.start_run()
    loads.measure(0, earlier, EDGES, report())
    loads.start_run()
    loads.measure(0, active, EDGES, report())
    del earlier, active
    assert earlier_ref() is not None and active_ref() is not None

    def edges():
        yield EDGES[0]
        raise AssertionError('collector requested another edge after overflow')

    loads.measure(1, 2, edges(), report((1, 0)))
    assert loads.exceeded and earlier_ref() is None and active_ref() is None
    size = loads.size
    loads.start_run()
    loads.measure(2, 3, edges(), report())
    assert loads.size == size and loads.finish() is None
    assert calibration.finish() == (((((0, 1, 3, 6),), ((0, 1, 0, 6),)), (), {}),) * 2


def test_loop_cost_alone_can_exceed_budget():
    control = collector(())
    control.start_run()
    limit = control.size
    loads = collector((), limit=limit)
    loads.start_run()
    assert not loads.exceeded
    loads.measure(0, 1, (), report(drops=(('LOOP', 'A', 0),)))
    assert loads.size == limit
    loads.measure(1, 2, (), report(drops=(('LOOP', 'A', 1),)))
    assert loads.exceeded and loads.finish() is None


def test_fraction_cost_and_growing_end_width_are_charged_without_extra_rows():
    def measured(q):
        loads = LoadCollector(SCOPE, (AB,), 1, q)
        loads.start_run()
        loads.measure(0, 1, EDGES, report())
        return loads

    integer = measured(Fraction(1))
    fractional = measured(Fraction(1, 2))
    assert fractional.size - integer.size == len('"3/2"') - len('3')
    initial = fractional.size
    bound = Fraction(123456789, 10000000)
    fractional.measure(1, bound, EDGES, report())
    wider = fractional.size
    assert wider - initial >= len('"123456789/10000000"') - len('1')
    fractional.measure(bound, 13, EDGES, report())
    assert fractional.size == wider
    fractional.measure(13, bound + 13, EDGES, report())
    assert fractional.size == wider
    assert fractional.finish() == (((((0, bound + 13, Fraction(3, 2), 3),),), (), {}),)


def test_loss_alone_can_exceed_budget_and_release_all_series():
    own = (('at', 'A', 'no_route', 2), 3)
    omitted = (('out', BA, 'down', 1), 4)

    def measured(limit):
        loads = collector((AB,), limit=limit)
        loads.start_run()
        loads.measure(0, 1, EDGES, report(), (own, omitted))
        loads.measure(1, 2, EDGES, report(), (own,))
        return loads

    loads = measured(1 << 20)
    ((_, _, losses),) = loads.finish()
    assert losses == {('at', 'A', 'no_route', 2): [(0, 2, 3)]}
    assert measured(loads.size).finish() is not None
    assert measured(loads.size - 1).finish() is None
