"""Calendar tests use a counting resolver, independent of topology and forwarding."""

from dataclasses import dataclass, replace
from fractions import Fraction
from types import SimpleNamespace as Row
from typing import NamedTuple

import pytest

nm = pytest.importorskip('netlab_model')
from netlab_sim._operations import Operations  # noqa: E402


def phase(after=0, down=False):
    return Row(after=after, down=down)


def task(plan, member, duration, rank=(), phases=None):
    return Row(
        identity=(plan, 'nodes', member),
        cause=None,
        duration=duration,
        bounds=(),
        rank=rank,
        phases=phases or (phase(),),
    )


def plan(name, tasks, windows=None, gate=(), policies=()):
    return Row(
        name=name,
        tasks=tasks,
        windows=windows,
        gate=gate,
        gate_policies=policies,
        max_parallel=None,
    )


@dataclass(frozen=True)
class Fault:
    member: str
    end: int
    start: int = 0
    causes: tuple = (('down', None),)


@dataclass(frozen=True)
class Actions:
    tasks: tuple
    effects: tuple


class Snapshot(NamedTuple):
    faults: tuple
    jobs: tuple
    withdrawals: tuple

    @property
    def failures(self):
        return nm.CaseRows()

    @property
    def drains(self):
        return Actions(self.jobs, (self.jobs, self.withdrawals))


class Counts:
    def __init__(self, members=(), minimum=0, limits=()):
        self.members = set(members)
        self.minimum = minimum
        self.limits = limits

    def failed(self, task, active):
        return any(f.member == task.identity[-1] for f in active)

    def usage(self, active, tasks, drains):
        occupied = {x.member for x in active}
        occupied.update(x.identity[2] for x, _ in (*tasks, *drains))
        return tuple(len(s & occupied) for s in self.limits)

    def broken(self, active, tasks):
        down = {x.member for x in active}
        down.update(t.identity[2] for t, p in tasks if t.phases[p].down)
        up = len(self.members - down)
        return (
            (Row(bound='min_up', index=0, value=up, limit=self.minimum),)
            if up < self.minimum
            else (),
        )

    def touched(self, t, active, tasks=()):
        taken = {a.member for a in active} | {x.identity[2] for x, _ in tasks}
        return (0,) if t.identity[2] in self.members - taken else ()

    def resolve(self, active, *, tasks, drains, capacities=()):
        assert not capacities
        return Snapshot(
            tuple(active),
            tuple((t.identity[2], p) for t, p in tasks),
            tuple((g.identity[2], p) for g, p in drains),
        )


def calendar(resolver, plans=(), health=None, gate=None, horizon=100):
    policies = () if health is None else (health,)
    groups = (
        ()
        if not policies
        else (Row(identity=('auto', 'nodes', 'g'), policy=0, rank=()),)
    )
    time = Row(
        maintenance=plans,
        health=policies,
        groups=groups,
        limits=tuple(
            Row(domain=str(i), kind='nodes', max_unavailable=cap)
            for i, (_, cap) in enumerate(resolver.limits)
        ),
        horizon=horizon,
    )
    resolver.limits = tuple(s for s, _ in resolver.limits)
    events = []
    ops = Operations(time, resolver, None, gate, events.append)
    return ops, events


def policy(delay=5, hold=0, phases=None, respect=()):
    return Row(
        name='auto',
        groups=(0,),
        for_time=delay,
        hold=hold,
        phases=(phase(),) if phases is None else phases,
        respect=respect,
    )


def test_health_hold_escalation_and_summary():
    ops, events = calendar(Counts('ab', 2), health=policy(5, 2, (phase(), phase(3))))
    for t, members in [
        (1, 'a'),
        (4, 'b'),
        (6, 'b'),
        (9, 'b'),
        (10, ''),
        (11, 'a'),
        (12, ''),
        (14, ''),
    ]:
        ops.advance(Fraction(t), tuple(Fault(n, 100) for n in members))
    assert [(e.instant, e.kind) for e in events] == [
        (1, 'health_broken'),
        (6, 'health_phase'),
        (9, 'health_phase'),
        (10, 'health_restored'),
        (11, 'health_broken'),
        (12, 'health_restored'),
        (14, 'health_end'),
    ]
    assert events[0].breaches == (
        {'bound': 'min_up', 'index': 0, 'value': 1, 'limit': 2},
    )
    assert events[2].phase == 1


def test_audit_sees_due_reaction_and_recovery_but_not_sampled_repair():
    calls = []

    def gate(call):
        calls.append(call)
        return ()

    jobs = [task('os', 'a', 9, phases=(phase(0, True), phase(8)))]
    ops, _ = calendar(
        Counts('ab', 2), [plan('os', jobs, gate=('safe',))], policy(5, 2), gate
    )
    ops.advance(Fraction(0), (Fault('x', 3),))
    (call,) = calls
    assert [t for t, _ in call.states] == [0, 5, 8, 9]
    assert [s[2] for _, s in call.states] == [
        (),
        (('g', 0),),
        (('g', 0),),
        (('g', 0),),
    ]
    assert call.case[0][0].end == 100
    assert all(s[0][0].end == 100 for _, s in call.states)


def test_task_return_on_new_failure_and_retry_at_repair():
    jobs = [task('os', 'a', 9, phases=(phase(), phase(2, True), phase(8)))]
    ops, events = calendar(
        Counts('ab', 1), [plan('os', jobs, policies=(0,))], policy(phases=())
    )
    for t in (0, 1, 2, 5, 7, 9, 13, 14):
        ops.advance(Fraction(t), (Fault('b', 14),) if 1 <= t < 5 or 9 <= t < 14 else ())
    assert [(e.instant, e.kind) for e in events if e.kind.startswith('task')] == [
        (0, 'task_start'),
        (2, 'task_return'),
        (5, 'task_start'),
        (7, 'task_phase'),
        (13, 'task_phase'),
        (14, 'task_end'),
    ]


def test_nightly_rollout_with_two_plans_and_shared_limit():
    window = Row(start=0, end=3600, period=86400)
    plans = [plan(n, [task(n, n, 3600, (i,))], (window,)) for i, n in enumerate('ab')]
    ops, events = calendar(Counts(limits=[(set('ab'), 1)]), plans, horizon=90001)
    now = Fraction(0)
    while now is not None:
        now = ops.advance(now, ())
    assert [(e.instant, e.kind) for e in events if e.kind != 'task_wait'] == [
        (0, 'task_start'),
        (3600, 'task_end'),
        (86400, 'task_start'),
        (90000, 'task_end'),
    ]


def test_horizon_includes_delayed_return_and_unaffected_work_can_start():
    first = task('os', 'a', 8, rank=(1,), phases=(phase(0, True),))
    second = task('os', 'c', 8, rank=(2,))
    ops, events = calendar(
        Counts('ab', 2),
        [plan('os', [first, second], policies=(0,))],
        policy(5, 3),
        horizon=10,
    )
    ops.advance(Fraction(0), ())
    assert events[0].reason['kind'] == 'health'
    assert events[1].kind == 'task_start'
    ops, events = calendar(
        Counts('ab', 2),
        [plan('os', [first], gate=('check',))],
        policy(5, 3),
        horizon=10,
    )
    ops.advance(Fraction(0), ())
    assert events[0].reason == {'kind': 'horizon', 'at': 11}


def test_gate_return_for_wrong_question_is_an_error():
    t = task('os', 'a', 5)
    ops, _ = calendar(
        Counts(),
        [plan('os', [t], gate=('check',))],
        gate=lambda _: ({'question': 'other'},),
    )
    with pytest.raises(ValueError, match='unrequested'):
        ops.advance(Fraction(0), ())


def test_complete_factory_in_twenty_batches_if_the_gate_holds():
    # 40 leaves, 20 spines, disjoint selectors sharing the same five pod caps.
    jobs = [[], []]
    pods = [set() for _ in range(5)]
    leaves = set()
    for tier, width in enumerate((8, 4)):
        for slot in range(width):
            for pod in range(5):
                name = f'n{tier}-{slot}-{pod}'
                jobs[tier].append(
                    task(
                        str(tier),
                        name,
                        2400,
                        (tier, slot, pod),
                        (phase(), phase(600, True), phase(2280)),
                    )
                )
                pods[pod].add(name)
                if not tier:
                    leaves.add(name)
    calendar_limits = [(pod, 1) for pod in pods] + [(leaves, 2)]
    window = Row(start=0, end=14400, period=86400)
    plans = [plan(str(i), work, (window,)) for i, work in enumerate(jobs)]
    ops, events = calendar(Counts(limits=calendar_limits), plans, horizon=604800)
    now = Fraction(0)
    while now is not None:
        now = ops.advance(now, ())
    ends = [event.instant for event in events if event.kind == 'task_end']
    assert len(ends) == 60
    assert len(set(ends)) == 20
    assert max(ends) == 264000


def test_summary_clips_at_coverage_and_counts_a_finish_at_the_horizon():
    jobs = [
        task('os', 'a', 6, rank=(1,)),
        task('os', 'b', 7, rank=(2,)),
        task('os', 'c', 7, rank=(3,)),
    ]
    ops, _ = calendar(
        Counts('x', 1, [(set('abc'), 2)]), [plan('os', jobs)], policy(1, 2), horizon=6
    )
    for t in (0, 1, 3):
        ops.advance(Fraction(t), (Fault('x', 100),))
    health, tasks = ops.summary(Fraction(6))
    assert health == (
        {'group': ('auto', 'nodes', 'g'), 'broken': ((0, 6),), 'drained': ((1, 6, 0),)},
    )
    assert tasks == (
        {'plan': 'os', 'done': 1, 'not_started': 1, 'not_finished': 1, 'end': None},
    )
    assert ops.summary(Fraction(1))[0][0]['drained'] == ()


def test_running_gate_blocks_a_new_start_until_repair():
    calls = []

    def gate(call):
        calls.append(
            (
                call.time,
                call.candidate is None,
                tuple(t.identity[-1] for t in call.admitted),
            )
        )
        return ()

    plans = [
        plan('os', [task('os', 'a', 9)], gate=('safe',)),
        plan('fw', [task('fw', 'b', 3)], windows=(Row(start=2, end=8, period=None),)),
    ]
    ops, _ = calendar(Counts(), plans, gate=gate)
    for t in (0, 1, 2, 5, 9):
        ops.advance(Fraction(t), (Fault('x', 7),) if 1 <= t < 5 else ())
    assert calls == [(0, False, ()), (1, True, ()), (2, False, ()), (5, True, ())]


def test_common_queue_disputes_unranked_reaction_and_work():
    from netlab_sim._admission import Contention

    plans = [plan('os', [task('os', 'b', 9)])]
    ops, _ = calendar(
        Counts('a', 1, [(set('bg'), 1)]), plans, health=policy(0, respect=(0,))
    )
    with pytest.raises(Contention) as e:
        ops.advance(Fraction(0), (Fault('a', 50),))
    assert e.value.keys == (0, 1)


def test_returned_work_wakes_at_the_next_window():
    job = task('os', 'a', 8, phases=(phase(), phase(2, True)))
    ops, events = calendar(
        Counts('ab', 1),
        [plan('os', [job], (Row(start=0, end=8, period=12),), policies=(0,))],
        policy(phases=()),
    )
    assert ops.advance(Fraction(0), ()) == 2
    assert ops.advance(Fraction(2), (Fault('b', 12),)) == 12
    assert events[-1].kind == 'task_return'


@pytest.mark.parametrize('duration', [10, 60])
def test_forecast_contention_blocks_only_work_reaching_the_dispute(duration):
    class Planes(Counts):
        def broken(self, active, tasks):
            return super().broken(active, tasks) * 2

    plans = [
        plan(
            'os',
            [task('os', 'z', duration)],
            (Row(start=10, end=100, period=None),),
            gate=('safe',),
        )
    ]
    ops, events = calendar(
        Planes('a', 1, [(set('gh'), 1)]),
        plans,
        policy(60, respect=(0,)),
        lambda call: (),
    )
    ops.time.groups += (Row(identity=('auto', 'nodes', 'h'), policy=0, rank=()),)
    ops = Operations(ops.time, ops.resolver, None, ops.gate, events.append)
    for t in (0, 1, 10, 20, 30, 90):
        ops.advance(Fraction(t), (Fault('a', 30),) if 1 <= t < 30 else ())
    waits = [e for e in events if e.kind == 'task_wait']
    if duration == 10:
        assert [e.instant for e in waits] == [0]
        assert [
            (e.instant, e.kind) for e in events if e.kind in ('task_start', 'task_end')
        ] == [
            (10, 'task_start'),
            (20, 'task_end'),
        ]
        return
    assert waits[-1].instant == 10 and waits[-1].reason == dict(
        kind='order',
        at=61,
        members=(('auto', 'nodes', 'g'), ('auto', 'nodes', 'h')),
    )
    assert [(e.instant, e.kind) for e in events[-2:]] == [
        (30, 'task_start'),
        (90, 'task_end'),
    ]


def test_another_plans_unhealthy_group_does_not_block_an_untouched_task():
    plans = [
        plan(
            'first', [task('first', 'a', 24, phases=(phase(0, True),))], policies=(0,)
        ),
        plan(
            'second',
            [task('second', 'g', 2, phases=(phase(0, True),))],
            (Row(start=2, end=40, period=None),),
            policies=(0,),
        ),
    ]
    ops, events = calendar(Counts('abcdef', 5), plans, policy(phases=()))
    for t in (0, 1, 2):
        ops.advance(Fraction(t), (Fault('b', 50),) if t else ())
    assert [(e.instant, e.identity[-1]) for e in events if e.kind == 'task_start'] == [
        (0, 'a'),
        (2, 'g'),
    ]


@pytest.mark.parametrize('ranked', [False, True])
def test_pre_shutdown_review_preserves_order_or_disputes(ranked):
    from netlab_sim._admission import Contention

    jobs = [
        task('os', node, 9, (i,) if ranked else (), (phase(), phase(2, True)))
        for i, node in enumerate('ab')
    ]
    ops, events = calendar(
        Counts('abx', 1), [plan('os', jobs, policies=(0,))], policy(phases=())
    )
    fault = (Fault('x', 50),)
    ops.advance(Fraction(0), ())
    ops.advance(Fraction(1), fault)
    if not ranked:
        with pytest.raises(Contention):
            ops.advance(Fraction(2), fault)
        return
    ops.advance(Fraction(2), fault)
    assert [(e.kind, e.identity[-1]) for e in events if e.instant == 2] == [
        ('task_phase', 'a'),
        ('task_return', 'b'),
    ]
    assert events[-1].reason['at'] == 2
    for t in (9, 11, 18):
        ops.advance(Fraction(t), fault)
    assert [(e.instant, e.identity[-1]) for e in events if e.kind == 'task_end'] == [
        (9, 'a'),
        (18, 'b'),
    ]


def test_two_slots_one_ranked_and_one_unranked_winner():
    from netlab_sim._admission import Contention

    jobs = [
        task('os', node, 9, rank)
        for node, rank in zip('abc', [(), (1,), (2,)], strict=True)
    ]
    ops, _ = calendar(Counts(limits=[(set('abc'), 2)]), [plan('os', jobs)])
    with pytest.raises(Contention):
        ops.advance(Fraction(0), ())


def test_unrelated_escalation_after_the_horizon_does_not_block_work():
    job = task('os', 'z', 10)
    windows = (Row(start=840, end=990, period=None),)
    calls = []
    ops, events = calendar(
        Counts('l', 1),
        [plan('os', [job], windows, gate=('safe',))],
        policy(30, phases=(phase(), phase(270))),
        lambda call: calls.append(call) or (),
        horizon=1000,
    )
    for t in (0, 800, 830, 840, 850):
        ops.advance(Fraction(t), (Fault('l', 1500),) if t else ())
    assert [(e.instant, e.kind) for e in events if e.kind.startswith('task_')] == [
        (0, 'task_wait'),
        (840, 'task_start'),
        (850, 'task_end'),
    ]
    assert [t for t, _ in calls[0].states] == [840]


def test_wait_does_not_repeat_a_static_question_until_the_state_changes(monkeypatch):
    plans = [plan('os', [task('os', 'a', 5)], gate=('safe',))]
    ops, events = calendar(Counts(), plans, gate=lambda call: ())
    seen = []

    def verdict(request):
        seen.append(request.time)
        if not request.case[0]:
            return {
                'kind': 'gate',
                'checks': ({'question': 'safe', 'at': request.time},),
            }
        return None

    monkeypatch.setattr(ops, '_check', verdict)
    for t in (0, 1, 2, 3):
        ops.advance(Fraction(t), (Fault('x', 10),) if t == 3 else ())
    assert seen == [0, 3]
    assert [(e.instant, e.kind) for e in events] == [
        (0, 'task_wait'),
        (3, 'task_start'),
    ]


def test_running_policy_can_recover_when_the_drain_is_released(monkeypatch):
    plans = [
        plan('os', [task('os', 'a', 10)], gate=('safe',)),
        plan('fw', [task('fw', 'b', 3)], (Row(start=3, end=10, period=None),)),
    ]
    ops, events = calendar(Counts('l', 1), plans, policy(0, 2), lambda call: ())

    def verdict(request):
        if request.case[2]:
            return {
                'kind': 'gate',
                'checks': ({'question': 'safe', 'at': request.time},),
            }
        return None

    monkeypatch.setattr(ops, '_check', verdict)
    for t in (0, 1, 2, 3, 4):
        ops.advance(Fraction(t), (Fault('l', 2),) if t == 1 else ())
    assert [(e.instant, e.identity[-1]) for e in events if e.kind == 'task_start'] == [
        (0, 'a'),
        (4, 'b'),
    ]


def test_a_denied_task_can_need_two_unranked_winners_to_step_aside():
    from netlab_sim._admission import Contention

    jobs = [task('os', node, 10) for node in 'abc']
    limits = [(set('ac'), 1), (set('bc'), 1)]
    ops, _ = calendar(Counts(limits=limits), [plan('os', jobs)])
    with pytest.raises(Contention) as e:
        ops.advance(Fraction(0), ())
    assert e.value.keys == (0, 1, 2)


def test_released_group_frees_capacity_for_a_down_start_at_the_same_instant():
    work = task('os', 'b', 5, phases=(phase(down=True),))
    ops, events = calendar(
        Counts('a', 1, [(set('gb'), 1)]),
        [plan('os', [work], (Row(start=3, end=9, period=None),))],
        policy(0, respect=(0,)),
    )
    ops.advance(Fraction(0), (Fault('a', 3),))
    ops.advance(Fraction(3), ())
    assert [e.instant for e in events if e.kind == 'task_start'] == [3]


@pytest.mark.parametrize('delay', [0, 3, 5])
def test_health_at_the_handover_keeps_the_original_deadline(delay):
    work = task('os', 'b', 5, phases=(phase(down=True),))
    ops, events = calendar(
        Counts('ab', 2),
        [plan('os', [work], (Row(start=3, end=9, period=None),))],
        policy(delay),
    )
    for t in (0, 3, 5, 8):
        ops.advance(Fraction(t), (Fault('a', 3),) if not t else ())
    assert [(e.instant, e.kind) for e in events if e.kind.startswith('health_')] == [
        (0, 'health_broken'),
        (delay, 'health_phase'),
        (8, 'health_restored'),
        (8, 'health_end'),
    ]


def test_forecast_uses_mean_boundaries_and_retries_only_the_relevant_gate(monkeypatch):
    plans = [plan('os', [task('os', 'a', 5)], gate=('safe',))]
    ops, events = calendar(Counts(), plans, gate=lambda call: ())
    ops.next_gate_change = (
        lambda questions, at: 3 if 'safe' in questions and at < 3 else None
    )
    seen = []

    def verdict(request):
        seen.append([t for t, case in request.states])
        return {'kind': 'gate'} if request.time < 3 else None

    monkeypatch.setattr(ops, '_check', verdict)
    assert ops.advance(Fraction(0), ()) == 3
    assert ops.advance(Fraction(3), ()) == 8
    assert seen == [[0, 3], [3]]
    assert [(e.instant, e.kind) for e in events] == [
        (0, 'task_wait'),
        (3, 'task_start'),
    ]


def test_forecast_applies_only_the_trials_pending_installations():
    ops, _ = calendar(Counts(), [plan('os', [task('os', 'a', 5)])])
    ops.advance(Fraction(0), ())
    ops.time.fields = (
        Row(name='attrs.version', forms=tuple({'value': i} for i in range(3))),
    )
    ops.values[0, 0] = 1
    ops.running[0] = replace(ops.running[0], assignments=(((0, 0), 2),))
    trial = ops._projection(Fraction(20))
    trial.advance(Fraction(5), ())
    assert trial.values[0, 0] == 2
    assert ops.values[0, 0] == 1
    ops.advance(Fraction(5), ())
    assert ops.values == trial.values


def test_shifted_forecast_boundary_is_the_only_feasible_start(monkeypatch):
    work = task('os', 'a', 2, phases=(phase(), phase(1, True)))
    window = Row(start=20, end=23, period=None)
    ops, events = calendar(
        Counts(), [plan('os', [work], (window,), gate=('safe',))], gate=lambda call: ()
    )
    ops.next_gate_change = lambda names, at: 22 if at < 22 else None
    seen = []

    def verdict(request):
        seen.append([t for t, _ in request.states])
        if any(t < 22 and ('a', 1) in case[1] for t, case in request.states):
            return {'kind': 'gate'}
        return None

    monkeypatch.setattr(ops, '_check', verdict)
    assert ops.advance(Fraction(0), ()) == 20
    assert ops.advance(Fraction(20), ()) == 21
    assert ops.advance(Fraction(21), ()) == 22
    assert seen == [[20, 21], [21, 22]]
    assert [e.instant for e in events if e.kind == 'task_start'] == [21]


def test_gate_reads_mean_during_health_hold_after_work_only():
    work = task('os', 'a', 2, phases=(phase(down=True),))
    calls = []
    ops, _ = calendar(
        Counts('a', 1),
        [plan('os', [work], gate=('safe',))],
        policy(0, hold=3),
        lambda call: calls.append(call) or (),
    )
    ops.next_gate_change = lambda names, at: next((b for b in (3, 6) if b > at), None)
    assert ops.advance(Fraction(0), ()) == 2
    (request,) = calls
    assert [(t, bool(case[2])) for t, case in request.states] == [
        (0, True),
        (2, True),
        (3, True),
    ]


def test_another_jobs_end_is_fixed_when_retrying_a_later_start(monkeypatch):
    plans = [
        plan('os', [task('os', 'a', 10)]),
        plan(
            'fw',
            [task('fw', 'b', 2)],
            (Row(start=1, end=20, period=None),),
            gate=('safe',),
        ),
    ]
    ops, _ = calendar(Counts(), plans, gate=lambda call: ())
    change = Fraction(10001, 1000)
    ops.next_gate_change = lambda names, at: change if at < change else None
    monkeypatch.setattr(ops, '_check', lambda request: {'kind': 'gate'})
    assert ops.advance(Fraction(0), ()) == 1
    # Only the two-unit candidate shifts. Moving the running job's end
    # would repeat the same rejection every 0.001 until the boundary.
    assert ops.advance(Fraction(1), ()) == change - 2


def test_retry_shift_includes_a_health_timer_started_by_the_candidate(monkeypatch):
    work = task('os', 'a', 5, phases=(phase(down=True),))
    ops, _ = calendar(
        Counts('a', 1), [plan('os', [work], gate=('safe',))], policy(2), lambda call: ()
    )
    ops.next_gate_change = lambda names, at: 4 if at < 4 else None
    monkeypatch.setattr(ops, '_check', lambda request: {'kind': 'gate'})
    assert ops.advance(Fraction(0), ()) == 2


def test_campaign_withdraws_a_wait_once_and_can_request_the_same_work_again():
    from netlab_sim._campaigns import Campaigns
    from tests.test_campaigns import release

    first = release('pilot', 0, ((0, 1),), n=1)
    next_release = release('next', 1, ((0, 0),), n=1)
    next_release.stages[0].rollback.plans = (0,)
    campaigns = Campaigns(
        (first, next_release), (Row(initial=(0,)),), (((0,),), ((0,),))
    )
    job = task('apply', 'a', 2)
    window = Row(start=10, end=20, period=None)
    resolver = Counts()
    resolver.broken = lambda active, tasks: (bool(active),)
    resolver.failed = lambda task, active: False
    ops, events = calendar(resolver, (plan('apply', (job,), (window,)),))
    ops.pairs[0] = (0, 0)
    ops.campaigns = campaigns
    ops.values = campaigns.initial.copy()
    ops.advance(Fraction(0), ())
    ops.advance(Fraction(1), ())
    ops.advance(Fraction(2), (Fault('a', 4),))
    assert [(a.instant, a.kind) for a in events if a.identity == job.identity] == [
        (0, 'task_wait'),
        (1, 'task_withdrawn'),
    ]
    assert [a.kind for a in events if a.instant == 1] == [
        'campaign_stage',
        'campaign_displaced',
        'campaign_finished',
        'task_withdrawn',
    ]
    gone = next(a for a in events if a.kind == 'task_withdrawn')
    assert gone.reason is None
    assert ops.summary(Fraction(1))[1][0]['not_started'] == 1
    assert not list(ops.outcomes(Fraction(3)))
    assert ops.summary(Fraction(3))[1][0]['not_started'] == 0
    ops.advance(Fraction(3), (Fault('a', 4),))
    assert [(a.instant, a.reason) for a in events if a.kind == 'task_wait'] == [
        (0, {'kind': 'windows'}),
        (3, {'kind': 'windows'}),
    ]
    assert ops.summary(Fraction(3))[1][0]['not_started'] == 0
    assert ops.summary(Fraction(4))[1][0]['not_started'] == 1


def test_gate_wait_in_a_new_window_dates_the_projected_phase(monkeypatch):
    windows = [Row(start=t, end=t + 4, period=None) for t in (2, 12)]
    job = task('os', 'a', 2, phases=(phase(), phase(1, True)))
    ops, events = calendar(
        Counts(), [plan('os', [job], windows, gate=('safe',))], gate=lambda _: ()
    )

    def verdict(request):
        return {
            'kind': 'gate',
            'checks': ({'question': 'safe', 'at': request.states[1][0]},),
        }

    monkeypatch.setattr(ops, '_check', verdict)
    for t in (2, 3, 8, 12, 13):
        ops.advance(Fraction(t), ())
    assert [
        (e.instant, e.reason['checks'][0]['at'])
        for e in events
        if e.reason['kind'] == 'gate'
    ] == [(2, 3), (12, 13)]


def test_a_running_gate_dates_a_new_wait_at_the_current_instant(monkeypatch):
    plans = [
        plan('os', [task('os', 'a', 9)], gate=('safe',)),
        plan('fw', [task('fw', 'b', 2)], (Row(start=3, end=10, period=None),)),
    ]
    ops, events = calendar(Counts(), plans, gate=lambda _: ())

    def verdict(request):
        if request.case[0]:
            return {
                'kind': 'gate',
                'checks': ({'question': 'safe', 'at': request.time},),
            }

    monkeypatch.setattr(ops, '_check', verdict)
    ops.advance(Fraction(0), ())
    for t in (1, 3):
        ops.advance(Fraction(t), (Fault('x', 7),))
    assert events[-1].instant == 3
    assert events[-1].reason['checks'][0]['at'] == 3


def test_notice_moves_a_shutdown_to_the_announced_repair(monkeypatch):
    job = task('service', 'x', 5, phases=(phase(), phase(2, True)))
    ops, events = calendar(
        Counts(), [plan('service', [job], gate=('safe',))], gate=lambda _: ()
    )
    cut = Fault('y', 9, start=1)
    ops.announced = (cut,)
    seen = []

    def check(request):
        seen.append([(t, bool(faults)) for t, (faults, _, _) in request.states])
        for at, (faults, jobs, _) in request.states:
            if faults and ('x', 1) in jobs:
                return {'kind': 'gate', 'checks': ({'question': 'safe', 'at': at},)}

    monkeypatch.setattr(ops, '_check', check)
    ops.advance(Fraction(3), (cut,))
    assert seen == [[(3, True), (5, True)]]
    assert ops.wake == 7
    ops.advance(Fraction(7), (cut,))
    assert seen[-1] == [(7, True), (9, False)]
    assert [(e.instant, e.kind) for e in events] == [
        (3, 'task_wait'),
        (7, 'task_start'),
    ]


def test_gate_sees_only_announced_edges_within_the_work_and_its_reactions():
    calls = []
    job = task('service', 'x', 5)
    ops, _ = calendar(
        Counts(),
        [plan('service', [job], gate=('safe',))],
        gate=lambda call: calls.append(call) or (),
    )
    ops.announced = (Fault('y', 4, start=2), Fault('z', 8, start=6))
    ops.advance(Fraction(0), (Fault('unknown', 1),))
    (call,) = calls
    assert [
        (t, [(f.member, f.end) for f in faults]) for t, (faults, _, _) in call.states
    ] == [
        (0, [('unknown', 100)]),
        (2, [('unknown', 100), ('y', 4)]),
        (4, [('unknown', 100)]),
    ]


def test_repair_opens_only_the_affected_question():
    calls = []
    plans = [
        plan('os', [task('os', 'a', 8, rank=(1,))], gate=('one',)),
        plan('fw', [task('fw', 'b', 8, rank=(2,))], gate=('two',)),
    ]
    ops, _ = calendar(Counts(), plans, gate=lambda call: calls.append(call) or ())
    cut = Fault('b', 3)
    ops.announced = (cut,)
    ops.advance(Fraction(0), (cut,))
    assert [
        (c.questions, [t for t, _ in c.states])
        for c in calls
        if c.candidate.identity[0] == 'fw'
    ] == [(('one', 'two'), [3])]


def test_known_repair_reopens_a_health_policy_at_the_shifted_start():
    job = task('os', 'a', 5, phases=(phase(), phase(2, True)))
    ops, events = calendar(
        Counts('ab', 1), [plan('os', [job], policies=(0,))], policy(phases=())
    )
    cut = Fault('b', 9, start=1)
    ops.announced = (cut,)
    assert ops.advance(Fraction(3), (cut,)) == 7
    ops.advance(Fraction(7), (cut,))
    assert [(e.instant, e.kind) for e in events if e.kind.startswith('task')] == [
        (3, 'task_wait'),
        (7, 'task_start'),
    ]


def test_unknown_repair_keeps_a_failed_target_out_of_the_gate():
    job = task('service', 'x', 5)
    ops, events = calendar(
        Counts(),
        [plan('service', [job], gate=('safe',))],
        gate=lambda _: pytest.fail('the work cannot take x down twice'),
    )
    ops.advance(Fraction(0), (Fault('x', 1),))
    assert [event.kind for event in events] == ['task_start']


def test_notice_during_preparation_waits_until_shutdown_to_return_work(monkeypatch):
    job = task('service', 'x', 5, phases=(phase(), phase(2, True)))
    ops, events = calendar(
        Counts(), [plan('service', [job], gate=('safe',))], gate=lambda _: ()
    )

    def verdict(request):
        for at, (faults, jobs, _) in request.states:
            if faults and ('x', 1) in jobs:
                return {'kind': 'gate', 'checks': ({'question': 'safe', 'at': at},)}

    monkeypatch.setattr(ops, '_check', verdict)
    cut = Fault('y', 9, start=6)
    ops.advance(Fraction(3), ())
    ops.announced = (cut,)
    ops.advance(Fraction(4), ())
    ops.advance(Fraction(5), ())
    assert ops.advance(Fraction(6), (cut,)) == 7
    ops.advance(Fraction(7), (cut,))
    assert [(e.instant, e.kind) for e in events] == [
        (3, 'task_start'),
        (5, 'task_return'),
        (7, 'task_start'),
    ]
    assert events[1].reason['checks'][0]['at'] == 6


def test_a_different_gate_violation_still_records_a_new_wait(monkeypatch):
    job = task('service', 'x', 5)
    ops, events = calendar(
        Counts(), [plan('service', [job], gate=('safe',))], gate=lambda _: ()
    )

    def verdict(request):
        check = {
            'question': 'safe',
            'at': request.time,
            'violations': ({'value': 1 + (request.time >= 2)},),
        }
        return {'kind': 'gate', 'checks': (check,)}

    monkeypatch.setattr(ops, '_check', verdict)
    ops.announced = (Fault('y', 9, start=6),)
    for t in (0, 1, 2):
        ops.advance(Fraction(t), ())
    assert [e.instant for e in events] == [0, 2]


def test_announced_end_at_horizon_never_presents_a_repaired_state():
    calls = []
    job = task('os', 'x', 10)
    ops, _ = calendar(
        Counts(),
        [plan('os', [job], gate=('safe',))],
        gate=lambda call: calls.append(call) or (),
        horizon=10,
    )
    ops.announced = (Fault('y', 10, start=2),)
    ops.advance(Fraction(0), ())
    (call,) = calls
    assert [(t, bool(faults)) for t, (faults, _, _) in call.states] == [
        (0, False),
        (2, True),
    ]


def test_a_known_outage_during_health_hold_is_checked_until_release():
    calls = []
    job = task('os', 'x', 2, phases=(phase(down=True),))
    ops, _ = calendar(
        Counts('x', 1),
        [plan('os', [job], gate=('safe',))],
        policy(0, hold=3),
        lambda call: calls.append(call) or (),
    )
    ops.announced = (Fault('y', 7, start=4),)
    ops.advance(Fraction(0), ())
    (call,) = calls
    assert [(t, bool(fs), bool(drains)) for t, (fs, _, drains) in call.states] == [
        (0, False, True),
        (2, False, True),
        (4, True, True),
    ]


def test_instant_drain_allows_another_start_and_its_own_instant_drain():
    class Pairs(Counts):
        members_by_group = (set('ab'), set('bc'))

        def broken(self, active, tasks):
            down = {t.identity[-1] for t, p in tasks if t.phases[p].down}
            return tuple(
                (Row(bound='min_up', index=0, value=1, limit=2),)
                if members & down
                else ()
                for members in self.members_by_group
            )

        def usage(self, active, tasks, drains):
            taken = {t.identity[-1] for t, _ in tasks}
            for g, _ in drains:
                taken |= self.members_by_group[int(g.identity[-1])]
            return (len(taken),)

    jobs = [task('os', x, 5, (i,), (phase(down=True),)) for i, x in enumerate('abc')]
    resolver = Pairs(limits=[(set('abc'), 1)])
    ops, events = calendar(resolver, [plan('os', jobs)], policy(0))
    groups = tuple(
        Row(identity=('auto', 'nodes', str(i)), policy=0, rank=()) for i in range(2)
    )
    ops.time.groups = groups
    ops = Operations(ops.time, resolver, None, None, events.append)
    ops.advance(Fraction(1), ())
    assert [
        (e.kind, e.identity[-1])
        for e in events
        if e.kind in ('health_phase', 'task_start')
    ] == [
        ('task_start', 'a'),
        ('health_phase', '0'),
        ('task_start', 'b'),
        ('health_phase', '1'),
        ('task_start', 'c'),
    ]
    assert [e.identity[-1] for e in events if e.kind == 'task_wait'] == ['b', 'c']


def test_a_strangers_health_clock_does_not_extend_the_gate_into_peak_demand():
    job = task('os', 'x', 2, phases=(phase(down=True),))
    calls = []
    windows = (Row(start=4, end=8, period=None),)
    ops, _ = calendar(
        Counts('y', 1),
        [plan('os', [job], windows, gate=('safe',))],
        policy(25),
        lambda call: calls.append(call) or (),
        horizon=40,
    )
    ops.next_gate_change = lambda names, t: 20 if t < 20 else None
    cut = Fault('y', 39, start=1)
    ops.advance(Fraction(1), (cut,))
    ops.advance(Fraction(4), (cut,))
    (call,) = calls
    assert [t for t, _ in call.states] == [4]


def test_unrelated_announced_cut_owns_its_own_deadline_past_the_horizon():
    job = task('os', 'x', 5)
    ops, events = calendar(
        Counts('y', 1),
        [plan('os', [job], gate=('safe',))],
        policy(9),
        lambda call: (),
        horizon=10,
    )
    ops.announced = (Fault('y', 10, start=2),)
    ops.advance(Fraction(0), ())
    assert [event.kind for event in events] == ['task_start']


def one_at_a_time(call):
    """Refuse any second work beside a running one."""
    works = [task.identity for task in (*call.admitted, call.candidate) if task]
    if len(works) < 2:
        return ()
    violation = {
        'state': tuple(works),
        'study': None,
        'case': 0,
        'bound': 'max_loss',
        'key': 0,
        'value': 1,
        'limit': 0,
    }
    return ({'question': 'safe', 'at': call.time, 'violations': (violation,)},)


def test_rank_orders_gated_works_whatever_the_order_of_their_plans():
    west = plan('west', [task('west', 'b', 60, (2,))], gate=('safe',))
    east = plan('east', [task('east', 'c', 60, (1,))], gate=('safe',))
    for plans in ([west, east], [east, west]):
        ops, events = calendar(Counts(), plans, gate=one_at_a_time, horizon=200)
        for t in (0, 60, 120):
            ops.advance(Fraction(t), ())
        assert [
            (e.instant, e.kind, e.identity[-1])
            for e in events
            if e.kind in ('task_start', 'task_end')
        ] == [
            (0, 'task_start', 'c'),
            (60, 'task_end', 'c'),
            (60, 'task_start', 'b'),
            (120, 'task_end', 'b'),
        ]


def test_the_gate_of_a_running_work_holds_back_a_candidate_without_one():
    plans = [
        plan('g', [task('g', 'b', 60, (1,))], gate=('safe',)),
        plan('u', [task('u', 'c', 60, (2,))]),
    ]
    ops, events = calendar(Counts(), plans, gate=one_at_a_time, horizon=200)
    for t in (0, 60):
        ops.advance(Fraction(t), ())
    assert [
        (e.instant, e.kind, e.identity[-1])
        for e in events
        if e.kind in ('task_start', 'task_wait')
    ] == [(0, 'task_start', 'b'), (0, 'task_wait', 'c'), (60, 'task_start', 'c')]


def test_gate_follows_announced_repair_even_with_no_timer_on_the_drained_group():
    job = task('os', 'x', 2, phases=(phase(down=True),))
    calls = []
    ops, _ = calendar(
        Counts('x', 1),
        [plan('os', [job], gate=('safe',))],
        policy(4, hold=3),
        lambda call: calls.append(call) or (),
    )
    ops.announced = (Fault('x', 21, start=17),)
    ops.advance(Fraction(15), ())
    (call,) = calls
    # Without work the fault ends just as withdrawal would have started.
    # With work the group drains at 19 and stays out through the hold.
    assert [(t, bool(case[2])) for t, case in call.states] == [
        (15, False),
        (21, True),
    ]


def test_gate_drops_timer_only_tail_cancelled_by_announced_repair():
    job = task('os', 'x', 1, phases=(phase(down=True),))
    calls = []
    ops, _ = calendar(
        Counts('x', 1),
        [plan('os', [job], gate=('safe',))],
        policy(3, 1, (phase(), phase(4))),
        lambda call: calls.append(call) or (),
    )
    ops.announced = (Fault('x', 25, start=19),)
    ops.advance(Fraction(18), ())
    (call,) = calls
    # Both branches drain by 22. Repair at 25 cancels both escalations.
    # The target is already down from 19 to 22, so only 18 needs a check.
    assert [t for t, _ in call.states] == [18]


def test_another_cut_during_hold_can_reactivate_different_escalation_times():
    job = task('os', 'x', 1, phases=(phase(down=True),))
    calls = []
    ops, _ = calendar(
        Counts('xy', 2),
        [plan('os', [job], gate=('safe',))],
        policy(3, 3, (phase(), phase(5))),
        lambda call: calls.append(call) or (),
    )
    ops.announced = (Fault('x', 24, start=19), Fault('y', 28, start=25))
    ops.advance(Fraction(18), ())
    (call,) = calls
    # Both holds expire at 27. The second cut cancels release. Escalation
    # uses the original withdrawals at 21 and 22, so only 26..27 differs.
    assert [(t, case[2]) for t, case in call.states] == [
        (18, ()),
        (26, (('g', 1),)),
    ]


def test_release_after_admission_retries_with_a_fresh_health_clock(monkeypatch):
    work = task('os', 'b', 1, phases=(phase(down=True),))
    ops, events = calendar(
        Counts('ab', 2),
        [plan('os', [work], (Row(start=5, end=9, period=None),), gate=('safe',))],
        policy(1, hold=3),
        lambda _: (),
    )
    seen = []

    def check(request):
        seen.append((request.time, bool(request.states[0][1][2])))
        if any(case[2] for _, case in request.states):
            return {'kind': 'gate'}

    monkeypatch.setattr(ops, '_check', check)
    cut = Fault('a', 5, start=1)
    for t in (1, 2, 5, 8, 9):
        ops.advance(Fraction(t), (cut,) if t < 5 else ())
    assert seen == [(5, True), (5, True), (8, True), (8, False)]
    assert [e.kind for e in events if e.instant == 8] == [
        'health_end',
        'task_start',
        'health_broken',
    ]
    assert [e.kind for e in events if e.instant == 9] == ['task_end', 'health_restored']
