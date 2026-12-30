"""Answer the time questions of a NetLab-Model model by simulation."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import cached_property
from hashlib import sha256
from math import isfinite
from time import perf_counter
from typing import Literal, cast

import netlab_model as nm  # pyright: ignore[reportMissingImports]

from netlab_sim._adapter import (
    Disputed,
    Event,
    Flow,
    ModelNetwork,
    Schedule,
    capture_record,
    require_controller,
    require_gate,
)
from netlab_sim._agents.bgp import BgpAgent
from netlab_sim._agents.open_r import OpenRAgent, OpenRConfig, OpenRState, TimerError
from netlab_sim._base.core import Environment, SimTime
from netlab_sim._loads import (
    _LOAD_SIZE_LIMIT,
    LoadCollector,
    _LossKey,
    _RunSeries,
    loss_cause,
    loss_units,
)
from netlab_sim._model import derive
from netlab_sim._model.flows import (
    AmbiguousLoopShares,
    ControlledAdmissionBinds,
    ProfilePlacements,
    SharingDidNotSettle,
)
from netlab_sim._model.network import Network
from netlab_sim._operations import CallbackError, Gate, GateRequest, GateStopped
from netlab_sim._recovery import Recovery
from netlab_sim._runtime import Simulation
from netlab_sim._runtime.checkpoint import CheckpointUnavailable, SimulationCheckpoint
from netlab_sim._runtime.simulation import BudgetExceeded
from netlab_sim._runtime.timeline import FibEvent
from netlab_sim._tunnels import (
    Controller,
    ControllerRequest,
    Settled,
    TunnelControl,
)

__all__ = [
    'ControllerRequest',
    'GateRequest',
    'Outputs',
    'RunRange',
    'RunRefused',
    'TimeRuns',
    'check_request',
    'open_r_timers',
    'run',
]


def open_r_timers(request: nm.Request, domain: int) -> dict[str, nm.Number]:
    """Read the Open/R timers, with router defaults in the model's time unit."""
    time = request.time
    if time is None:
        raise ValueError('Open/R timers need a time question')
    model = request.model
    scale = 1000 if time.unit == 'ms' else 1
    written = time.open_r_timers(model, domain)
    spf = time.spf_delay(model, domain)
    try:
        config = replace(
            OpenRConfig(0, (), spf_delay=Fraction(spf) / scale),
            **{name: Fraction(value) / scale for name, value in written.items()},
        )
    except TimerError as error:
        name = model.domains.addresses[domain]
        raise nm.Refused(
            (nm.Refusal('range', f'{name}: {error}', elements=(name,)),)
        ) from error
    return {
        field: getattr(config, field) * scale
        for field in (
            'hold_time',
            'route_delete_delay',
            'linkflap_initial_backoff',
            'linkflap_max_backoff',
            'link_down_delay',
            'link_up_delay',
            'adjacency_delay',
            'hello_time',
            'fastinit_hello_time',
            'debounce_max',
        )
    }


class RunRefused(nm.Refused):
    """A refusal in a run after its failure at time zero has begun.

    `causes` has the `failure`, `effect` and `element` of each cause of the failure.
    They do not concern a refusal with the rule `missing-fact`.
    """

    def __init__(
        self,
        refusals: Sequence[nm.Refusal],
        causes: tuple[dict[str, nm.RecordValue], ...] = (),
    ) -> None:
        super().__init__(refusals)
        self.causes = causes


def check_request(
    request: nm.Request,
    *,
    gate: Gate | None = None,
    controller: Controller | None = None,
    repeatable_controller: bool = False,
) -> None:
    """Raise the refusal that `run` would raise, or return None.

    The check simulates every run up to the horizon, because some refusals, such
    as a missing `local_repair` or an overload with controlled admission, depend
    on the forwarding during convergence. It takes the gate and the controller
    as `run` does and measures nothing. A question that passes can still have
    runs that do not converge within the horizon.
    """
    runs = TimeRuns(
        request,
        gate=gate,
        controller=controller,
        repeatable_controller=repeatable_controller,
    )
    runs._execute(0, runs.count, check_only=True)


@dataclass(frozen=True, slots=True)
class Outputs:
    """What to record in each run besides loss, downtime, peak and convergence."""

    delivery: bool = False
    """Record the offered, delivered and excused rate of every demand leaf, and
    its loss rate by cause, for each interval between changes."""
    tables_at: tuple[nm.Number, ...] = ()
    """Record the installed forwarding tables at these offsets from the start of
    the run, in the model's time unit. An event at the same instant comes first."""
    loads: bool | tuple[str, ...] = False
    """Record load, capacity and loss over time in both directions of every link
    (`True`) or of the links with these addresses."""

    recovery: bool = False
    """Record changes in forwarding and the steps that caused them."""
    fullest: bool = False
    """Record the direction with the greatest share of its capacity in use, for
    each interval between changes."""

    def __post_init__(self) -> None:
        for name in ('recovery', 'fullest', 'delivery'):
            value = getattr(self, name)
            if type(value) is not bool:
                raise ValueError(
                    f'outputs.{name}: expected True or False, got {value!r}'
                )
        tables = self.tables_at
        if not isinstance(tables, Sequence) or isinstance(
            tables, (str, bytes, bytearray)
        ):
            raise ValueError(
                f'outputs.tables_at: expected a sequence of offsets, got {tables!r}'
            )
        for i, instant in enumerate(tables):
            if type(instant) not in (int, float, Fraction) or (
                type(instant) is float and not isfinite(instant)
            ):
                raise ValueError(
                    f'outputs.tables_at[{i}]: expected a finite number, got {instant!r}'
                )
        object.__setattr__(self, 'tables_at', tuple(tables))


_Status = Literal[
    'converged',
    'deadline_exceeded',
    'incomplete_baseline',
    'budget_exceeded',
    'gate_refused',
    'disputed',
]
_Direction = tuple[str, str, str]

_WARM_UP = 3600
"""Seconds before time zero in which routing agents and the controller settle."""


def _unsettled(sim: Simulation) -> bool:
    """Whether routing work or a session message is still on its way."""
    if any(
        isinstance(agent.state, OpenRState) and agent.state.pending
        for dev in sim.state.devices.values()
        if dev.config.enabled
        for agent in dev.agents.values()
    ):
        return True
    return sim.transport.in_flight() or any(
        sim.pipeline.by_offset[kind].pending
        for kind in (derive.CARRIER, derive.LAG, derive.IGP, derive.FIB, derive.AGENT)
    )


def _warm_up(
    sim: Simulation, tunnels: TunnelControl | None, protocol: str
) -> str | None:
    """Run up to time zero, outside the event budget. Return what did not settle."""
    budget, sim.event_budget = sim.event_budget, None
    steady = tunnels is None or tunnels.prepare(-_WARM_UP)
    sim.run_until(0)
    sim.event_budget, sim.events_dispatched = budget, 0
    if _unsettled(sim):
        return f'{protocol} did not settle in the {_WARM_UP} s before time zero'
    if not steady or (tunnels is not None and tunnels.pending):
        return 'the controller kept changing the tunnels before time zero'
    return None


@dataclass(frozen=True, slots=True)
class _Start:
    """The healthy start for one exact vector of offered flows."""

    flows: tuple[Flow, ...]
    network: Network | SimulationCheckpoint
    tunnels: Settled | None


class _Starts:
    """Keep the last start within one request, whose configuration is fixed."""

    def __init__(self, shared: bool) -> None:
        self.shared = shared
        self.last: _Start | None = None

    def of(self, model: ModelNetwork) -> _Start | None:
        last = self.last
        if last is not None and last.flows != model.flows:
            self.last = last = None
        return last

    def keep(
        self, model: ModelNetwork, sim: Simulation, tunnels: TunnelControl | None
    ) -> None:
        if not self.shared:
            return
        agents = sim.network.agents
        if not agents:
            if sim.env.peek() == float('inf'):
                self.last = _Start(
                    model.flows,
                    sim.network.fork(),
                    None if tunnels is None else tunnels.settled(),
                )
            return
        if any(type(agent) not in (OpenRAgent, BgpAgent) for agent in agents.values()):
            return
        settled = None if tunnels is None else tunnels._checkpoint_start()
        if tunnels is not None and settled is None:
            return
        try:
            self.last = _Start(
                model.flows,
                SimulationCheckpoint.capture(sim, model.network),
                settled,
            )
        except CheckpointUnavailable:
            self.last = None


def _require_model_version() -> None:
    """Refuse a NetLab-Model outside the bounds of the `model` extra."""
    install = "Run `pip install 'netlab-sim[model]'`"
    wrong = nm.version_mismatch('netlab_sim', 'netlab_model')
    if wrong is not None:
        raise ValueError(
            f'NetLab-Sim {wrong.version} requires NetLab-Model {wrong.needed}, '
            f'and {wrong.installed} is installed. {install}'
        )


def run(
    request: nm.Request,
    *,
    outputs: Outputs | None = None,
    gate: Gate | None = None,
    controller: Controller | None = None,
    repeatable_controller: bool = False,
    event_budget: int | None = None,
    baseline_iterations: int = derive.DEFAULT_CONVERGENCE_ITERATIONS,
) -> nm.Result[nm.TimeStudy]:
    """Simulate every run of a `loss_over_time` request.

    `request` comes from `netlab_model.ask`, and `netlab_model.attach` turns the
    returned result into an answer.

    Two kinds of question need a callback. If the `gate` of a maintenance plan
    has static questions, `gate` receives a `GateRequest` and returns a
    `netlab_model.GateResult` with the checks that block the work, or `()` to let
    it go on. Health policies in a gate need no callback, and a question that
    studies each task alone ignores gates. If the demands use the meshes of a
    `centralized_te` domain, `controller` receives a `ControllerRequest` and
    returns the `netlab_model.Tunnel` paths to install. An exception raised by a
    callback reaches the caller unchanged.

    By default every run asks the controller for the healthy tunnels again. Set
    `repeatable_controller` if its answer depends only on the topology and the
    offers of the call, not on `cycle`, `time` or earlier calls. Runs with the
    same offers at time zero then share those tunnels, which saves time.

    `baseline_iterations` limits the passes that bring the network to a steady
    state before a run. `event_budget`, a non-negative integer or None for no
    limit, counts the events from time zero on. A run covers less than the
    horizon if its network does not settle before time zero, if the next event
    would exceed the budget, or if a gate or a dispute between tasks stops it. So
    check `covered` of the run before reading its measurements as those of the
    whole horizon.
    """
    runs = TimeRuns(
        request,
        outputs=outputs,
        gate=gate,
        controller=controller,
        repeatable_controller=repeatable_controller,
        event_budget=event_budget,
        baseline_iterations=baseline_iterations,
    )
    return runs.assemble((runs.run_range(0, runs.count),))


_EndLoads = tuple[tuple[_Direction, nm.RecordValue], ...]


@dataclass(frozen=True, slots=True)
class _RangeStudy:
    runs: tuple[nm.TimeRunResult, ...]
    native: tuple[_EndLoads, ...]
    records: dict[str, nm.RecordValue]


@dataclass(frozen=True, slots=True)
class _RangeLoads:
    roster_bytes: int
    run_bytes: tuple[int, ...]
    series: tuple[_RunSeries, ...] | None


@dataclass(frozen=True, slots=True)
class _RangeKey:
    view: str
    document: str
    question: str
    counts: tuple[int, ...]
    q: Fraction
    outputs: Outputs
    event_budget: int | None
    baseline_iterations: int
    load_limit: int


@dataclass(frozen=True, slots=True)
class RunRange:
    """The runs of a time question from `start` up to but not including `stop`.

    `TimeRuns.run_range` makes it, and it can be sent to another process.
    `seconds` has the elapsed time of each run with any warm-up it needed, and is
    empty if the range was refused.
    """

    start: int
    stop: int
    seconds: tuple[float, ...]
    _key: _RangeKey
    _studies: dict[int, _RangeStudy]
    _loads: _RangeLoads | None
    _refusal: nm.Refused | nm.MissingInput | None = None

    @property
    def refused(self) -> bool:
        """Whether the range stopped on a refusal or a missing input."""
        return self._refusal is not None


class TimeRuns:
    """Calculate the runs of a time question in parts and join them.

    The arguments are those of `run`. Each process prepares its own instance
    from the same request and options, and keeps the settled start and its
    caches as long as it keeps the instance and its callbacks. The gate and the
    controller must give the same answer for the same input in every process.
    """

    def __init__(
        self,
        request: nm.Request,
        *,
        outputs: Outputs | None = None,
        gate: Gate | None = None,
        controller: Controller | None = None,
        repeatable_controller: bool = False,
        event_budget: int | None = None,
        baseline_iterations: int = derive.DEFAULT_CONVERGENCE_ITERATIONS,
    ) -> None:
        if outputs is None:
            outputs = Outputs()
        elif not isinstance(outputs, Outputs):
            raise ValueError(f'outputs: expected Outputs, got {outputs!r}')
        if type(baseline_iterations) is not int or baseline_iterations < 1:
            raise ValueError('baseline_iterations must be a positive integer')
        _require_model_version()
        if request.solver != 'netlab-sim' or request.time is None:
            raise ValueError('run expects a NetLab-Sim time request')
        require_gate(request, gate)
        controller = require_controller(request, controller)
        adapter = ModelNetwork(request)
        self._request = request
        self._adapter = adapter
        self._outputs = outputs
        self._scopes = request.network.bind_loads(outputs.loads)
        self._gate = gate
        self._controller = controller
        self._event_budget = event_budget
        self._baseline_iterations = baseline_iterations
        self._load_limit = _LOAD_SIZE_LIMIT
        self._counts = tuple(len(study.time_runs) for study in request.studies)
        self._count = sum(self._counts)
        self._starts = _Starts(
            (controller is None or repeatable_controller) and self._count > 1
        )
        horizon = request.time.horizon
        self._horizon = adapter.seconds(horizon)
        self._captures: dict[Fraction, Fraction] = {}
        for i, instant in enumerate(outputs.tables_at):
            at = adapter.seconds(instant)
            if not 0 <= instant < horizon or at in self._captures:
                raise ValueError(
                    f'outputs.tables_at[{i}]: expected a distinct offset in [0, horizon)'
                )
            self._captures[at] = adapter.offset(at)

    @property
    def count(self) -> int:
        """Number of runs, counting each study in the order of the request."""
        return self._count

    @cached_property
    def _key(self) -> _RangeKey:
        request = self._request
        return _RangeKey(
            nm.view_digest(request.model),
            'sha256:' + sha256(nm.write_model(request.model).encode()).hexdigest(),
            request.question,
            self._counts,
            self._adapter.q,
            self._outputs,
            self._event_budget,
            self._baseline_iterations,
            self._load_limit,
        )

    def _context(self, *, check_only: bool = False) -> dict[str, nm.RecordValue]:
        return {
            'model': {
                'digest': '' if check_only else self._key.view,
                'document_digest': '' if check_only else self._key.document,
            },
            'question': self._request.question,
        }

    def run_range(self, start: int, stop: int) -> RunRange:
        """Calculate the runs from `start` up to but not including `stop`.

        A refusal does not raise here. The range has `refused` set, and
        `assemble` raises the refusal.
        """
        if (
            type(start) is not int
            or type(stop) is not int
            or not 0 <= start <= stop <= self._count
            or (start == stop and self._count != 0)
        ):
            raise ValueError('Choose a nonempty range of runs from the time question')
        key = self._key
        try:
            result = self._execute(start, stop)
        except (nm.Refused, nm.MissingInput) as error:
            return RunRange(start, stop, (), key, {}, None, error)
        assert result is not None
        return result

    def _execute(
        self, start: int, stop: int, *, check_only: bool = False
    ) -> RunRange | None:
        request, adapter, scopes = self._request, self._adapter, self._scopes
        time = request.time
        assert time is not None
        digest = '' if check_only else self._key.view
        collector = (
            None
            if scopes is None
            else LoadCollector(
                scopes[0].scope,
                scopes[0].directions,
                len(request.studies),
                adapter.q,
                limit=self._load_limit,
            )
        )
        roster_bytes = 0 if collector is None else collector.size
        active = None if collector is None or collector.exceeded else collector
        run_bytes = []
        seconds = []
        studies = {}
        offset = 0
        try:
            for study_index, study in enumerate(request.studies):
                count = self._counts[study_index]
                first, last = max(0, start - offset), min(count, stop - offset)
                offset += count
                if first >= last:
                    continue
                records: dict[str, nm.RecordValue] = {}
                runs = []
                carried_rows = []
                for run_index in range(first, last):
                    began = perf_counter()
                    timed = study.time_runs[run_index]
                    context = self._context(check_only=check_only)
                    context['case'] = timed.case
                    if study.name is not None:
                        context['study'] = study.name
                    if timed.occurrence is not None:
                        context['occurrence'] = timed.occurrence
                    if time.task_alone:
                        context['task'] = cast(
                            nm.RecordValue, request.states[study.state].tasks[0]
                        )
                    if timed.control:
                        context['control'] = True
                    charged = 0
                    if active is not None:
                        charged = active.size
                        active.start_run()
                    bound = adapter
                    timeline = None
                    if request.demands.profiles is not None:
                        timeline = request.demand_timeline(study_index, run_index)
                        bound = adapter.with_amounts(timeline.amounts(0))
                    elif request.demands.drawn_scales:
                        bound = adapter.with_amounts(
                            request.run_amounts(study_index, run_index)
                        )
                    with _refusals(bound, timed) as watch:
                        row, carried = _run_one(
                            bound,
                            timed,
                            study.cases,
                            context,
                            digest,
                            f'study-{study_index}-run-{run_index}',
                            records,
                            self._horizon,
                            self._captures,
                            self._outputs,
                            study.state,
                            self._gate,
                            self._controller,
                            self._event_budget,
                            self._baseline_iterations,
                            active,
                            timeline,
                            (study_index, run_index),
                            self._starts,
                            watch,
                            check_only=check_only,
                        )
                    if active is not None:
                        run_bytes.append(active.size - charged)
                        if active.exceeded:
                            active = None
                    if row is not None:
                        seconds.append(perf_counter() - began)
                        runs.append(row)
                        carried_rows.append(carried)
                if not check_only:
                    studies[study_index] = _RangeStudy(
                        tuple(runs), tuple(carried_rows), records
                    )
        except CallbackError as error:
            callback_error = error.original
        else:
            if check_only:
                return None
            loads = (
                None
                if collector is None
                else _RangeLoads(roster_bytes, tuple(run_bytes), collector.finish())
            )
            return RunRange(start, stop, tuple(seconds), self._key, studies, loads)
        raise callback_error

    def assemble(self, ranges: Sequence[RunRange]) -> nm.Result[nm.TimeStudy]:
        """Join ranges into the result for `netlab_model.attach`.

        The ranges must come from the same request and options and cover every
        run once, in any order. If one was refused, the first refusal in run
        order is raised, and the runs after it may be missing.
        """
        ordered = sorted(ranges, key=lambda part: part.start)
        end = 0
        for part in ordered:
            if part._key != self._key:
                raise ValueError(
                    'Run range belongs to a different time question or options'
                )
            if (
                part.start != end
                or not part.start <= part.stop <= self._count
                or (part.start == part.stop and len(ordered) != 1)
            ):
                raise ValueError('Run ranges must cover the time question in order')
            if part._refusal is not None:
                raise part._refusal
            end = part.stop
        if not ordered or end != self._count:
            raise ValueError('Run ranges must cover the time question in order')

        scopes = self._scopes
        limit = self._range_load_limit(ordered) if scopes is not None else None
        if limit is not None:
            scopes = None
        series = _range_series(ordered)
        studies: list[list[nm.TimeRunResult]] = [[] for _ in self._counts]
        terminal: list[list[_EndLoads]] = [[] for _ in self._counts]
        records: list[dict[str, nm.RecordValue]] = [{} for _ in self._counts]
        for part in ordered:
            for index, chunk in part._studies.items():
                if scopes is None:
                    studies[index].extend(chunk.runs)
                else:
                    studies[index].extend(
                        _with_loads(row, scopes[0].scope, next(series))
                        for row in chunk.runs
                    )
                terminal[index].extend(chunk.native)
                records[index].update(chunk.records)
        return nm.Result(
            self._request.token,
            self._adapter.q,
            tuple(
                nm.TimeStudy(tuple(rows), records=record, scopes=scopes)
                for rows, record in zip(studies, records, strict=True)
            ),
            native=tuple(map(tuple, terminal)),
            load_size_limit=limit,
        )

    def _range_load_limit(self, ranges: Sequence[RunRange]) -> nm.LoadSizeLimit | None:
        first = ranges[0]._loads
        assert first is not None
        size = first.roster_bytes
        if size > self._load_limit:
            return nm.LoadSizeLimit(
                'load_size', self._load_limit, 'bytes', self._context()
            )
        for part in ranges:
            loads = part._loads
            assert loads is not None
            rows = (row for chunk in part._studies.values() for row in chunk.runs)
            for row, charge in zip(rows, loads.run_bytes, strict=False):
                size += charge
                if size > self._load_limit:
                    return nm.LoadSizeLimit(
                        'load_size', self._load_limit, 'bytes', row.context
                    )
        return None


def _range_series(ranges: Sequence[RunRange]) -> Iterator[_RunSeries]:
    for part in ranges:
        loads = part._loads
        assert loads is not None and loads.series is not None
        yield from loads.series


def _with_loads(
    row: nm.TimeRunResult, scope: nm.ScopeKey, series: _RunSeries
) -> nm.TimeRunResult:
    directions, loops, losses = series
    loaded = nm.LoadSeries(
        scope,
        tuple(
            tuple(nm.LoadInterval(*interval) for interval in direction)
            for direction in directions
        ),
        loops,
        tuple(
            nm.LoadLoss(
                cause,
                priority,
                tuple(
                    nm.LossInterval(*interval)
                    for interval in losses[side, place, cause, priority]
                ),
                out=cast(int, place) if side == 'out' else None,
                in_=cast(int, place) if side == 'in' else None,
                at=cast(str, place) if side == 'at' else None,
            )
            for side, place, cause, priority in sorted(losses, key=_loss_order)
        ),
    )
    return replace(row, loads=(loaded,))


@dataclass(slots=True)
class _Watch:
    """The schedule of a run, once its healthy network is ready."""

    schedule: Schedule | None = None


@contextmanager
def _refusals(adapter: ModelNetwork, timed: nm.TimedRun) -> Iterator[_Watch]:
    """Refuse what stops a run, and name its failure once that has begun."""
    watch = _Watch()
    try:
        try:
            yield watch
        except ControlledAdmissionBinds as error:
            adapter.binding_refusal(error)
        except AmbiguousLoopShares as error:
            adapter.loop_refusal(error)
        except SharingDidNotSettle as error:
            adapter.sharing_refusal(error)
        except ExceptionGroup as group:
            # A missing fact can be found both while a step is published and after it.
            errors = tuple(_leaves(group))
            refused = [error for error in errors if isinstance(error, nm.Refused)]
            if len(refused) < len(errors):
                raise
            refusals = dict.fromkeys(row for error in refused for row in error.refusals)
            raise nm.Refused(tuple(refusals)) from None
    except nm.Refused as error:
        causes = timed.initial.causes
        begun = watch.schedule is not None and watch.schedule.failed
        # A missing fact has its own place in the model, whichever run needs it first.
        if not begun or all(row.rule == 'missing-fact' for row in error.refusals):
            raise
        labels = nm.cause_labels(adapter.request.model, causes)
        failed = f'with {", ".join(repr(name) for _, name in labels)} failed'
        raise RunRefused(
            [
                row
                if row.rule == 'missing-fact' or failed in row.message
                else replace(row, message=f'W{failed[1:]}: {row.message}')
                for row in error.refusals
            ],
            tuple(map(adapter.cause_record, causes)),
        ) from None


def _leaves(error: Exception) -> Iterator[Exception]:
    """The exceptions in a group and in the groups inside it, in order."""
    if isinstance(error, ExceptionGroup):
        for inner in error.exceptions:
            yield from _leaves(inner)
    else:
        yield error


def _loss_order(key: _LossKey) -> tuple[object, ...]:
    side, place, cause, priority = key
    return (
        ('out', 'in', 'at').index(side),
        nm.address_order(place) if isinstance(place, str) else place,
        cause,
        priority,
    )


def _number(value: nm.Number) -> nm.RecordValue:
    # Integers are already exact. Do not pass fractional reductions through
    # binary64 at the result boundary.
    if not isinstance(value, Fraction):
        return value
    return value.numerator if value.denominator == 1 else cast(nm.RecordValue, value)


def _period(start: nm.Number, end: nm.Number) -> tuple[nm.RecordValue, ...]:
    return _number(start), _number(end)


def _event_rows(events: tuple[Event, ...]) -> tuple[dict[str, nm.RecordValue], ...]:
    rows: list[dict[str, nm.RecordValue]] = []
    for event in events:
        row: dict[str, nm.RecordValue] = {
            'instant': _number(event.instant),
            'position': event.position,
            'element': cast(nm.RecordValue, event.element),
            'kind': event.kind,
        }
        if event.details:
            row.update(event.details)
        if event.kind == 'demand_change' or event.kind.startswith('campaign_'):
            rows.append(row)
            continue
        if event.installed is None:
            row['cause'] = cast(nm.RecordValue, event.cause)
        else:
            read = cast(Fraction, event.installed['read'])
            row.update(event.installed, read=_number(read))
        if event.phase is not None:
            row['phase'] = event.phase
        if event.breaches:
            row['breaches'] = event.breaches
        if event.batch is not None:
            row['batch'] = event.batch
        elif event.change is not None:
            row['change'] = cast(nm.RecordValue, event.change)
        if event.work_effect is not None:
            row['work_effect'] = event.work_effect
        if event.reason is not None:
            row['reason'] = event.reason
        rows.append(row)
    return tuple(rows)


def _run_one(
    model: ModelNetwork,
    timed: nm.TimedRun,
    cases: nm.Cases,
    context: dict[str, nm.RecordValue],
    digest: str,
    name: str,
    records: dict[str, nm.RecordValue],
    horizon: Fraction,
    captures: dict[Fraction, Fraction],
    outputs: Outputs,
    state: int,
    gate: Gate | None,
    controller: Controller | None,
    event_budget: int | None,
    baseline_iterations: int,
    collector: LoadCollector | None,
    timeline: nm.DemandTimeline | None,
    indices: tuple[int, int],
    starts: _Starts,
    watch: _Watch,
    *,
    check_only: bool = False,
) -> tuple[nm.TimeRunResult | None, tuple[tuple[_Direction, nm.RecordValue], ...]]:
    """Return one run's time tables and the last covered interval's loads."""
    scheduler = None
    recovery = None
    stop_reason: nm.RecordValue | None = None
    taken: dict[Fraction, tuple[dict[str, object] | None, str | None]] = {}

    def result(
        status: _Status,
        covered: Fraction,
        *,
        loss: tuple[dict[str, nm.RecordValue], ...] = (),
        downtime: tuple[dict[str, nm.RecordValue], ...] = (),
        peak: dict[str, nm.RecordValue] | None = None,
        convergence: dict[str, nm.RecordValue] | None = None,
        events: tuple[Event, ...] = (),
        delivery: tuple[dict[str, nm.RecordValue], ...] = (),
        fullest: tuple[dict[str, nm.RecordValue], ...] = (),
    ) -> nm.TimeRunResult:
        coverage: dict[str, nm.RecordValue] = {
            'status': status,
            'horizon': _number(model.offset(horizon)),
            'covered': _period(0, covered),
            'rate_unit': model.request.network.units.rate,
            'time_unit': model.time.unit,
            'precision': model.request.network.units.precision,
            'quiet_time': model.time.quiet_time,
        }
        if model.request.controller is not None:
            coverage['controller'] = dict(model.request.controller.record())
        if stop_reason is not None:
            coverage['reason'] = stop_reason
        tables = None
        if captures:
            coverage['requested_tables'] = tuple(map(_number, captures.values()))
            missing = status if stop_reason is None else stop_reason
            tables = []
            for i, (at, instant) in enumerate(captures.items()):
                record, reason = taken.get(at, (None, missing))
                if record is None:
                    tables.append({'instant': _number(instant), 'reason': reason})
                else:
                    key = f'{name}-table-{i}'
                    records[key] = cast(nm.RecordValue, record)
                    tables.append({'instant': _number(instant), 'table': key})
        health, tasks = (
            scheduler.operations.summary(covered)
            if scheduler is not None and scheduler.operations is not None
            else ((), ())
        )
        return nm.TimeRunResult(
            health=health,
            tasks=tasks,
            context=context,
            run=coverage,
            loss=loss,
            downtime=downtime,
            peak=peak,
            convergence={} if convergence is None else convergence,
            events=_event_rows(events),
            recovery=None if recovery is None else recovery.row(covered),
            delivery=delivery if outputs.delivery else None,
            fullest=fullest if outputs.fullest else None,
            tables_at=None if tables is None else tuple(tables),
        )

    agents = model.bgp is not None or model.open_r
    warm = agents or controller is not None
    ready = starts.of(model)
    saved = None if ready is None else ready.network
    restored = None
    if isinstance(saved, SimulationCheckpoint):
        try:
            restored = saved.restore(model.network)
        except CheckpointUnavailable:
            starts.last = ready = saved = None
    try:
        sim = (
            restored
            if restored is not None
            else Simulation(
                Environment(initial_time=-_WARM_UP if warm and ready is None else 0),
                (saved if isinstance(saved, Network) else model.network).fork(),
                event_budget=event_budget,
                baseline_iterations=baseline_iterations,
                keep_roots=1,
                keep_records=0,
                keep_events=0,
                keep_arrays=False,
            )
        )
    except derive.ConvergenceLimit as error:
        stop_reason = str(error)
        return (None if check_only else result('incomplete_baseline', Fraction(0))), ()
    tunnels = None
    if controller is not None:
        settled = None if ready is None else ready.tunnels
        tunnels = TunnelControl(
            model, sim, controller, settled, record_recovery=outputs.recovery
        )
    if ready is None:
        if warm:
            stop_reason = _warm_up(sim, tunnels, 'Open/R' if model.open_r else 'BGP')
            if stop_reason is not None:
                return (
                    None if check_only else result('incomplete_baseline', Fraction(0))
                ), ()
        starts.keep(model, sim, tunnels)
    elif isinstance(saved, Network):
        assert sim.state is saved.state
    model.require_routing_timers(sim)
    if outputs.recovery:
        recovery = Recovery(model, sim, tunnels)
    scheduler = watch.schedule = model.schedule(
        sim, timed, state, gate, tunnels, indices
    )
    if timeline is not None:
        sim.network._profile_placements = ProfilePlacements(sim.state)
        scheduler.changes.offers(timeline)
    if tunnels is not None:
        tunnels.start()
    leaves = tuple((flow.demand, flow.expansion) for flow in model.flows)
    loss = [Fraction(0) for _ in leaves]
    downtime = dict.fromkeys(model.demands, Fraction(0))
    deliveries: list[dict[str, nm.RecordValue]] = []
    held: list[
        tuple[tuple[int, int, int, dict[str, int]], dict[str, nm.RecordValue]] | None
    ] = [None] * len(leaves) if outputs.delivery else []
    peak: tuple[Fraction, Fraction, list[_Direction]] | None = None
    fullest: list[dict[str, nm.RecordValue]] = []
    expanded = {wire.name for wire in model.wires.values() if wire.expanded}
    ranks: dict[_Direction, tuple[object, ...]] = {}

    def rank(direction: _Direction) -> tuple[object, ...]:
        known = ranks.get(direction)
        if known is None:
            known = ranks[direction] = tuple(map(nm.address_order, direction))
        return known

    def named(direction: _Direction) -> dict[str, nm.RecordValue]:
        link, sender, receiver = direction
        return {
            'link': link,
            'from': sender,
            **({'to': receiver} if link in expanded else {}),
        }

    def keep_fullest(
        start: Fraction, end: Fraction, tied: list[tuple[_Direction, int, int]]
    ) -> None:
        reading: dict[str, nm.RecordValue] = {}
        if tied:
            direction, load, capacity = min(tied, key=lambda one: rank(one[0]))
            reading = {
                'direction': named(direction),
                'load': _number(load * q),
                'capacity': _number(capacity * q),
                'ties': len(tied) - 1,
            }
        if fullest and {**fullest[-1], 'interval': None} == {
            'interval': None,
            **reading,
        }:
            began, _ = cast(
                tuple[nm.RecordValue, nm.RecordValue], fullest[-1]['interval']
            )
            fullest[-1]['interval'] = (began, _number(end))
        else:
            fullest.append({'interval': _period(start, end), **reading})

    last_fib: SimTime | None = None
    stable: SimTime = 0
    q = model.q

    def track_fib(record, events):
        nonlocal last_fib
        if any(isinstance(event, FibEvent) for event in events):
            last_fib = record.time

    sim.timeline.on_record.append(track_fib)

    def amounts(report):
        return tuple(report.demands[flow.id] for flow in model.flows)

    def measure_ordinary(start: SimTime, end: SimTime) -> None:
        nonlocal peak
        if check_only or end <= start:
            return
        assert report is not None
        a = model.offset(start)
        b = model.offset(end)
        dt = b - a
        offered: dict[str, int] = {}
        delivered: dict[str, int] = {}
        for i, ((demand, expansion), value) in enumerate(
            zip(leaves, amounts(report), strict=True)
        ):
            ask, got = int(value.offered), int(value.delivered)
            if not 0 <= got <= ask or value.lost != ask - got:
                raise RuntimeError(
                    f'inconsistent placement for demand {demand!r} at {a}'
                )
            loss[i] += q * (ask - got) * dt
            offered[demand] = offered.get(demand, 0) + ask
            delivered[demand] = delivered.get(demand, 0) + got
            if outputs.delivery:
                reasons: dict[str, int] = {}
                for reason, _, dropped in value.drops:
                    key = loss_cause(reason)
                    reasons[key] = reasons.get(key, 0) + int(dropped)
                excused = int(value.excused)
                reading = (ask, got, excused, reasons)
                interval = _period(a, b)
                previous = held[i]
                if previous is not None and previous[0] == reading:
                    row = previous[1]
                    began, ended = cast(
                        tuple[nm.RecordValue, nm.RecordValue], row['interval']
                    )
                    if ended == interval[0]:
                        row['interval'] = (began, interval[1])
                        continue
                deliveries.append(
                    {
                        'interval': interval,
                        'leaf': {'demand': demand, 'expansion': expansion},
                        'offered': _number(ask * q),
                        'delivered': _number(got * q),
                        'excused': _number(excused * q),
                        'loss': {
                            key: _number(amount * q)
                            for key, amount in sorted(reasons.items())
                        },
                    }
                )
                held[i] = reading, deliveries[-1]
        for demand, ask in offered.items():
            if delivered[demand] < ask:
                downtime[demand] += dt
        # The first of the fullest directions so far, and all with its share.
        carried, room = 0, 0
        tied: list[tuple[_Direction, int, int]] = []
        controlled = report.admission == 'controlled'
        for edge, direction, _ in model.directions(interval_state):
            capacity = int(report.capacity[edge])
            load = int(report.carried[edge])
            if load < 0 or (controlled and load > capacity):
                raise RuntimeError(
                    f'inconsistent load at {a} on {direction}: {load}/{capacity}'
                )
            if capacity <= 0:
                continue
            ahead = load * room - carried * capacity if tied else 1
            if ahead > 0:
                carried, room, tied = load, capacity, []
            if ahead >= 0:
                tied.append((direction, load, capacity))
        if tied and (peak is None or Fraction(carried, room) > peak[0]):
            peak = Fraction(carried, room), a, [one[0] for one in tied]
        if outputs.fullest:
            keep_fullest(a, b, tied)

    measure = measure_ordinary
    if collector is not None and not collector.exceeded:

        def measure_with_loads(start: SimTime, end: SimTime) -> None:
            measure_ordinary(start, end)
            if end > start and not collector.exceeded:
                assert report is not None
                edges = tuple(model.directions(interval_state, all_wires=True))
                collector.measure(
                    model.offset(start),
                    model.offset(end),
                    edges,
                    report,
                    loss_units(model, edges, report).items(),
                )

        measure = measure_with_loads

    def capture(at: Fraction) -> None:
        taken[at] = capture_record(model, sim, scheduler.case, at, digest)

    start: SimTime = 0
    # Events at 0 replace this state before any time passes. The loop judges what they leave.
    if sim.env.peek() > start:
        model.check_weights(sim.state, start, cases, timed.case)
    interval_state = sim.state
    report = interval_state.placement
    remaining = iter(sorted(captures))
    next_capture = next(remaining, None)
    end = horizon
    stopped: _Status | None = None
    while (
        instant := min(
            sim.env.peek(), horizon if next_capture is None else next_capture
        )
    ) < horizon:
        changed = False
        previous = interval_state
        covered_fib = last_fib
        try:
            while sim.env.peek() == instant:
                sim._step()
                changed = True
                if tunnels is not None and sim.env.peek() != instant:
                    for cycle in tunnels.step():
                        scheduler.installed(model.offset(instant), cycle)
                        last_fib = instant
        except BudgetExceeded:
            stopped = 'budget_exceeded'
        except Disputed as error:
            stopped, stop_reason = 'disputed', error.reason
        except GateStopped as error:
            stopped, stop_reason = 'gate_refused', error.reason
        if stopped is not None:
            end = Fraction(instant)
            last_fib = covered_fib
            break
        if changed:
            if recovery is not None:
                recovery.settled()
            current_report = sim.state.placement
            assert report is not None and current_report is not None
            model.check_repair(sim.state, current_report, tunnels)
            model.check_weights(sim.state, instant, cases, timed.case)
            if check_only:
                interval_state, report = sim.state, current_report
                continue
            placement_changed = previous.placement is not current_report
            if placement_changed or scheduler.changed_at == instant:
                measure(start, instant)
                start, interval_state = instant, sim.state
                # With no flows, runtime placement does not track capacity changes.
                # Derive the report for measurement without scheduling any work.
                report = (
                    current_report
                    if leaves
                    else sim.network._placement(interval_state).placement
                )
            # A new offer can change delivery on unchanged paths. Actual
            # table updates still restart quiet time at the same instant.
            if last_fib == instant or (
                placement_changed
                and previous.demands is sim.state.demands
                and (
                    previous.placement is None
                    or amounts(previous.placement) != amounts(current_report)
                )
            ):
                stable = instant
        if next_capture is not None and next_capture == instant:
            capture(next_capture)
            next_capture = next(remaining, None)
    if check_only:
        return None, ()
    measure(start, end)
    covered = model.offset(end)
    pending = _unsettled(sim) or (tunnels is not None and tunnels.pending)
    convergence: dict[str, nm.RecordValue] = {}
    # The quiet interval starts at the later of the last recorded event and the
    # last forwarding change within coverage, or at zero. An event that leaves
    # forwarding unchanged still restarts it, except for scheduled offers,
    # outage notices and end-of-coverage reports.
    # Pending routing work prevents convergence even after a quiet interval.
    quiet_start = max(
        (
            event.instant
            for event in scheduler.events
            if event.instant < covered
            and event.kind not in ('demand_change', 'outage_notice')
        ),
        default=Fraction(0),
    )
    quiet_start = max(quiet_start, model.offset(stable))
    if (
        stopped is None
        and not pending
        and quiet_start < covered
        and covered - quiet_start >= model.time.quiet_time
    ):
        convergence['stable_from'] = _number(quiet_start)
    if last_fib is not None:
        convergence['last_fib_update'] = _number(model.offset(last_fib))
    status = stopped or (
        'converged' if 'stable_from' in convergence else 'deadline_exceeded'
    )
    peak_row = None
    if peak is not None:
        utilization, at, directions = peak
        peak_row = {
            'utilization': _number(utilization),
            'start': _number(at),
            'directions': tuple(map(named, sorted(directions, key=rank))),
        }
    period = _period(0, covered)
    loads = (
        tuple(
            (direction, _number(int(report.carried[edge]) * q))
            for edge, direction, _ in model.directions(interval_state, all_wires=True)
        )
        if covered
        else ()
    )
    return result(
        status,
        covered,
        loss=tuple(
            {
                'period': period,
                'leaf': {'demand': demand, 'expansion': expansion},
                'volume': _number(volume),
            }
            for (demand, expansion), volume in zip(leaves, loss, strict=True)
        )
        if covered
        else (),
        downtime=tuple(
            {'period': period, 'demand': demand, 'duration': _number(duration)}
            for demand, duration in downtime.items()
        )
        if covered
        else (),
        peak=peak_row,
        convergence=convergence,
        events=scheduler.visible_events(covered),
        delivery=tuple(deliveries),
        fullest=tuple(fullest),
    ), loads
