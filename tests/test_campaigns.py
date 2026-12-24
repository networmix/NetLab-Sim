from fractions import Fraction
from types import SimpleNamespace as Row

from netlab_sim._campaigns import Campaigns, ValueFaults, releases


def release(name, start, changes, n=2, hold=0, after=1, done=1):
    return Row(
        name=name,
        start=start,
        set=changes,
        targets=tuple(range(n)),
        judges=tuple((i,) for i in range(n)),
        stages=(
            Row(
                hold=hold,
                done=done,
                plans=(0,) * n,
                rollback=None if after is None else Row(after=after, plans=(1,) * n),
            ),
        ),
    )


def clock(*campaigns, fields=1):
    time = Row(campaigns=campaigns, fields=[Row(initial=(0, 0)) for _ in range(fields)])
    events = []
    c = Campaigns(time.campaigns, time.fields, tuple((r.targets,) for r in campaigns))
    values = c.initial.copy()

    def advance(t, *bad):
        for patch in c.patches.values():
            for pair, value in patch:
                if values[pair] == value:
                    c.history[pair] = c.proposed[pair]
        return c.advance(
            Fraction(t),
            values,
            tuple(i in bad for i in range(2)),
            lambda k, kind, **data: events.append((t, k, kind, data)),
        )

    return c, values, events, advance


def test_bad_leaf_switch_keeps_rollback_deadline():
    c, v, events, advance = clock(release('pilot', 0, ((0, 1),), hold=1, after=3))
    advance(0)
    assert c.patches == {(0, 0): (((0, 0), 1),), (0, 1): (((1, 0), 1),)}
    v[0, 0] = v[1, 0] = 1
    assert advance(1, 0) == 4
    assert advance(2, 1) == 4
    advance(4, 1)
    assert c.patches == {(1, 0): (((0, 0), 0),), (1, 1): (((1, 0), 0),)}
    assert events == [
        (0, 0, 'stage', {'stage': 0}),
        (1, 0, 'affected', {'affected': 1, 'targets': (0,)}),
        (1, 0, 'sick', {'ill': 1, 'of': 2, 'targets': (0,)}),
        (2, 0, 'affected', {'affected': 2, 'targets': (1,)}),
        (2, 0, 'sick', {'ill': 1, 'of': 2, 'targets': (1,)}),
        (4, 0, 'closed', {'stage': 0}),
    ]


def test_another_field_can_move_while_one_is_sick():
    c, v, events, advance = clock(
        release('software', 0, ((0, 1),), after=None),
        release('config', 2, ((1, 1),)),
        fields=2,
    )
    advance(0)
    v[0, 0] = 1
    advance(1, 0)
    advance(2, 0)
    assert c.patches[0, 1] == (((1, 1), 1),)
    advance(3)
    assert c.patches[0, 1] == (((1, 0), 1), ((1, 1), 1))


def test_only_remaining_owned_fields_count_after_partial_takeover():
    c, v, events, advance = clock(
        release('pair', 0, ((0, 1), (1, 1))), release('config', 2, ((1, 2),)), fields=2
    )
    advance(0)
    v[0, 0] = v[1, 0] = 1
    advance(2)
    assert events[-1] == (2, 0, 'finished', {'stage': 0})


def test_displaced_after_sickness_still_closes_and_never_comes_back():
    c, v, events, advance = clock(
        release('old', 0, ((0, 1),), after=2), release('new', 2, ((0, 2),), after=5)
    )
    advance(0)
    v[0, 0] = v[1, 0] = 1
    advance(1, 0)
    advance(2, 0)
    v[0, 0] = v[1, 0] = 2
    advance(3, 0)
    advance(8, 0)
    assert [t for t, k, kind, data in events if kind == 'closed'] == [3, 8]
    assert c.patches[1, 0] == (((0, 0), 0),)


def fault(start=None, after=0, lasts=None):
    return Row(
        target=0,
        carriers={(1,), (2,)},
        start=start,
        after=after,
        lasts=lasts,
    )


def test_clock_belongs_to_a_continuous_match():
    clock = ValueFaults((fault(after=2),), 1, 50)

    def step(t, v):
        return clock.advance(t, {(0, 0): v})

    assert step(0, 1) == ((), {}, 2)
    assert step(1, 0) == ((), {}, None)
    assert step(2, 1) == ((), {}, 4)
    assert step(3, 2) == ((), {}, 4)
    assert step(4, 2) == ((), {0: (4, 50)}, None)
    assert step(5, 1) == ((), {}, None)
    assert releases(clock.faults[0], clock.fields, {(0, 0): 0})
    assert step(6, 0) == ((0,), {}, None)
    assert step(7, 1) == ((), {}, 9)


def test_timed_repair_survives_a_replacement_without_firing_again():
    clock = ValueFaults((fault(lasts=3),), 1, 50)
    assert clock.advance(0, {(0, 0): 1}) == ((), {0: (0, 3)}, 3)
    assert not releases(clock.faults[0], clock.fields, {(0, 0): 0})
    assert clock.advance(1, {(0, 0): 0}) == ((), {}, 3)
    assert clock.advance(2, {(0, 0): 1}) == ((), {}, 3)
    assert clock.advance(3, {(0, 0): 1}) == ((0,), {}, None)
    assert clock.advance(5, {(0, 0): 1}) == ((), {}, None)
    assert clock.advance(6, {(0, 0): 0}) == ((), {}, None)
    assert clock.advance(7, {(0, 0): 1}) == ((), {0: (7, 10)}, 10)


def test_at_t_only_and_from_t_onwards():
    clock = ValueFaults((fault(start=5, lasts=3), fault(start=5)), 1, 50)
    assert clock.advance(0, {(0, 0): 0}) == ((), {}, 5)
    assert clock.advance(5, {(0, 0): 0}) == ((), {}, None)
    assert clock.advance(6, {(0, 0): 1}) == ((), {1: (6, 50)}, None)
    assert clock.advance(7, {(0, 0): 0}) == ((1,), {}, None)
    assert clock.advance(8, {(0, 0): 1}) == ((), {1: (8, 50)}, None)


def test_changed_ill_count_does_not_restart_the_sickness_clock():
    c, v, events, advance = clock(release('pilot', 0, ((0, 1),), hold=1, after=3))
    advance(0)
    v[0, 0] = v[1, 0] = 1
    assert advance(1, 0) == 4
    assert advance(2, 0, 1) == 4
    assert events[-1] == (2, 0, 'sick', {'ill': 2, 'of': 2, 'targets': (0, 1)})


def test_restoration_restarts_the_hold_even_when_the_original_value_is_back():
    old = release('old', 0, ((0, 1),), hold=3)
    new = release('new', 3, ((0, 2),), after=1)
    c, values, events, advance = clock(old, new)
    advance(0)
    values[0, 0] = values[1, 0] = 1
    assert advance(1) == 3
    advance(3)
    values[0, 0] = values[1, 0] = 2
    assert advance(4, 1) == 5
    advance(5, 1)
    assert c.patches[1, 0] == (((0, 0), 1),)
    values[0, 0] = values[1, 0] = 1
    assert advance(6) == 9
    advance(9)
    assert [(at, kind) for at, k, kind, _ in events if k == 0] == [
        (0, 'stage'),
        (3, 'displaced'),
        (5, 'restored'),
        (9, 'finished'),
    ]


def test_new_stage_adds_targets_and_uses_its_own_rollback_after_finishing():
    pilot = release('pilot', 0, ((0, 1),), after=None)
    other = release('wide', 0, ((0, 1),), after=Fraction(1, 3))
    pilot.stages += other.stages
    pilot.stages[1].plans = (2, 2)
    c = Campaigns((pilot,), (Row(initial=(0, 0)),), (((0,), (0, 1)),))
    values = c.initial.copy()
    events = []

    def step(t, ill=False):
        return c.advance(
            Fraction(t),
            values,
            (False, ill),
            lambda k, kind, **data: events.append(kind),
        )

    step(0)
    assert c.patches == {(0, 0): (((0, 0), 1),)}
    values[0, 0] = 1
    c.history.update(c.proposed)
    step(1)
    assert c.patches == {(2, 1): (((1, 0), 1),)}
    values[1, 0] = 1
    c.history.update(c.proposed)
    step(2)
    assert step(3, True) == Fraction(10, 3)
    step(Fraction(10, 3), True)
    assert events == ['stage', 'stage', 'finished', 'affected', 'sick', 'closed']
    assert c.patches == {(1, 0): (((0, 0), 0),), (1, 1): (((1, 0), 0),)}


def test_affected_counts_distinct_installed_targets_even_below_the_sick_threshold():
    spec = release('pilot', 0, ((0, 1),), done=Fraction(1, 2))
    _, values, events, advance = clock(spec)
    advance(0, 1)
    values[0, 0] = values[1, 0] = 1
    advance(1, 0)
    advance(2)
    advance(3, 0)
    advance(4, 0, 1)
    advance(5, 0, 1)
    advance(6, 0)
    assert [
        (t, kind, data)
        for t, _, kind, data in events
        if kind not in ('stage', 'finished')
    ] == [
        (1, 'affected', {'affected': 1, 'targets': (0,)}),
        (4, 'affected', {'affected': 2, 'targets': (1,)}),
        (4, 'sick', {'ill': 2, 'of': 2, 'targets': (0, 1)}),
        (5, 'closed', {'stage': 0}),
    ]


def test_a_failure_exactly_at_takeover_counts_before_displacement():
    _, values, events, advance = clock(
        release('old', 0, ((0, 1),)), release('new', 2, ((0, 2),))
    )
    advance(0)
    values[0, 0] = values[1, 0] = 1
    advance(1)
    advance(2, 0)
    advance(3, 0, 1)
    assert [kind for t, k, kind, _ in events if k == 0 and t >= 2] == [
        'affected',
        'displaced',
        'sick',
        'closed',
    ]


def test_reinstallation_during_repair_arms_a_new_failure_after_repair():
    clock = ValueFaults((fault(after=5, lasts=4),), 1, 50)
    assert clock.advance(0, {(0, 0): 1}) == ((), {}, 5)
    assert clock.advance(5, {(0, 0): 1}) == ((), {0: (5, 9)}, 9)
    assert clock.advance(6, {(0, 0): 0}) == ((), {}, 9)
    assert clock.advance(7, {(0, 0): 1}) == ((), {}, 9)
    assert clock.advance(9, {(0, 0): 1}) == ((0,), {}, 12)
    assert clock.advance(12, {(0, 0): 1}) == ((), {0: (12, 16)}, 16)


def test_a_new_failure_due_exactly_at_repair_starts_at_the_same_instant():
    clock = ValueFaults((fault(after=2, lasts=4),), 1, 50)
    clock.advance(0, {(0, 0): 1})
    clock.advance(2, {(0, 0): 1})
    clock.advance(3, {(0, 0): 0})
    clock.advance(4, {(0, 0): 1})
    assert clock.advance(6, {(0, 0): 1}) == ((0,), {0: (6, 10)}, 10)


def test_rollback_restores_each_targets_actual_history_without_bypassing_a_pause():
    old = release('old', 0, ((0, 1),), after=None)
    new = release('new', 2, ((0, 2),), after=1)
    c, values, _, advance = clock(old, new)
    advance(0)
    values[0, 0] = 1
    advance(1, 0)
    advance(2, 0)
    values[1, 0] = 2
    advance(3, 0, 1)
    advance(4, 0, 1)
    assert c.patches == {(1, 1): (((1, 0), 0),)}
    values[1, 0] = 0
    advance(5, 0)
    assert not c.patches and c.paused == {(0, 1): 'old'}
    advance(6)
    assert c.patches == {(0, 1): (((1, 0), 1),)}


def test_only_the_new_plan_installs_when_a_stage_opens_as_another_closes():
    old = release('old', 0, ((0, 1),), after=2)
    new = release('new', 2, ((0, 2),), hold=0)
    new.stages[0].plans = (2, 2)
    new.stages += (new.stages[0],)
    c, values, _, advance = clock(old, new)
    c.stages = (((0, 1),), ((1,), (1, 0)))
    advance(0)
    values[0, 0] = 1
    advance(1, 0)
    advance(2, 0)
    values[1, 0] = 2
    advance(3, 0)
    assert c.patches == {(2, 0): (((0, 0), 2),)}


def test_sick_successor_does_not_keep_a_closed_version_in_service():
    old = release('old', 0, ((0, 1),), after=2)
    new = release('new', 2, ((0, 2),), after=None)
    new.stages[0].plans = (2, 2)
    c, values, _, advance = clock(old, new)
    advance(0)
    values[0, 0] = 1
    advance(1, 0)
    advance(2, 0)
    values[1, 0] = 2
    advance(3, 0, 1)
    assert c.patches == {(1, 0): (((0, 0), 0),)}
    assert c.paused == {(2, 0): 'new'}
    advance(4, 0)
    assert c.patches == {(2, 0): (((0, 0), 2),)}


def test_restoration_precedes_the_first_failure_on_a_reclaimed_target():
    old = release('old', 0, ((0, 1),))
    new = release('new', 2, ((0, 2),), after=1)
    _, values, events, advance = clock(old, new)
    advance(0)
    values[0, 0] = values[1, 0] = 1
    advance(1)
    advance(2)
    values[1, 0] = 2
    advance(3, 1)
    advance(4, 0, 1)
    assert [kind for t, k, kind, _ in events if k == 0 and t == 4] == [
        'restored',
        'affected',
        'sick',
    ]


def test_empty_rollback_leaves_the_target_free_for_its_owner():
    slow = release('slow', 0, ((0, 2),), hold=20, after=None)
    slow.stages += (slow.stages[0],)
    fast = release('fast', 2, ((0, 1),))
    revert = release('revert', 4, ((0, 0),))
    c, values, _, advance = clock(slow, fast, revert)
    c.stages = (((1,), (1, 0)), ((0,),), ((0,),))
    advance(0)
    values[1, 0] = 2
    advance(1)
    advance(2)
    values[0, 0] = 1
    advance(3, 0)
    advance(4, 0)
    values[0, 0] = 0
    advance(5)
    advance(8, 0)
    advance(9, 0)
    assert c.clocks[1].closed and c.clocks[2].closed
    assert not c.patches
    advance(21)
    assert c.patches == {(0, 0): (((0, 0), 2),)}
    assert c.proposed[0, 0] == (0,)
