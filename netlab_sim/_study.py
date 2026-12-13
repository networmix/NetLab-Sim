"""Serial transient and availability studies over independent network forks.

Flow rates use bit/s and loss integrals use bits.
"""

from __future__ import annotations

import csv
import json
from collections import Counter
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from enum import Enum
from ipaddress import IPv6Address
from pathlib import Path
from time import perf_counter
from typing import Any

from netlab_sim._core import Environment, SimTime
from netlab_sim._model import derive
from netlab_sim._model.addressing import to_address
from netlab_sim._model.interfaces import AdminState
from netlab_sim._model.network import Network
from netlab_sim._model.srv6 import policy_status
from netlab_sim._model.state import NetworkState, StateDelta
from netlab_sim._runtime.failures import (
    FailureSet,
    FaultEvent,
    LeaseRegistry,
    Process,
    Schedule,
    _nonnegative,
    resolve_groups,
)
from netlab_sim._runtime.maintenance import (
    Gate,
    GateRefused,
    Maintenance,
    Plan,
    plans_by_name,
)
from netlab_sim._runtime.simulation import Simulation
from netlab_sim._runtime.timeline import Event, FibEvent, PlacementEvent, Record


class Stability(str, Enum):
    """Outputs that must stay quiet for the requested simulated interval."""

    ROUTING = 'routing'
    PROGRAMMING = 'programming'
    DELIVERY = 'delivery'
    ALL = 'all'


_UNITS = {'rate': 'bit/s', 'volume': 'bit', 'time': 's'}


@dataclass(frozen=True)
class Workload:
    """Baseline workload, not a protocol throughput or scale guarantee.

    Prefixes are distinct (AF, network, length) in the baseline RIBs;
    rib_rows counts their per-device/client copies. Unknown future event
    rate and duration are None; describe() accepts declared values.
    """

    devices: int
    links: int
    prefixes: int
    rib_rows: int
    demands: int
    classes: int
    agents: int
    sessions: int
    event_rate: float | None
    duration: float | None
    retention: tuple[tuple[str, Any], ...]


def _future(start: SimTime, delay: float, name: str) -> float:
    import math

    _nonnegative(delay, name)
    end = float(start + delay)
    if not math.isfinite(end) or (delay > 0 and end <= start):
        raise ValueError(f'{name} must advance the finite float clock')
    return end


def _window_options(
    warmup: float,
    event_budget: int | None,
    stability: Stability | str | None,
    quiet: float,
) -> Stability:
    _nonnegative(warmup, 'warmup')
    _nonnegative(quiet, 'quiet')
    if event_budget is not None and (
        isinstance(event_budget, bool)
        or not isinstance(event_budget, int)
        or event_budget < 0
    ):
        raise ValueError('event_budget must be a non-negative integer or None')
    return Stability.ALL if stability is None else Stability(stability)


def _device_programmed(dev: Any) -> bool:
    for af, epoch in dev.resolver_input_epoch.items():
        outcome = dev.resolver_outcomes.get(af)
        if outcome is None or outcome.processed_epoch != epoch:
            return False
    if dev.srv6_policies is not None:
        table = dev.srv6_policies
        if any(
            table.states.get(key) is None
            or table.states[key].programming != 'INSTALLED'
            for key in table.policies
        ):
            return False
    return True


class _StabilityWindow:
    def __init__(self, sim: Simulation, start: SimTime, kind: Stability, quiet: float):
        self.sim = sim
        self.kind, self.quiet = kind, quiet
        self.start = start
        self.observation: _StudyObservation = sim._study_observation  # type: ignore[attr-defined]
        self.routing = kind in (Stability.ALL, Stability.ROUTING)
        self.programming = kind in (Stability.ALL, Stability.PROGRAMMING)
        self.delivery = kind in (Stability.ALL, Stability.DELIVERY)
        self.pending = {
            name
            for name, dev in sim.state.devices.items()
            if self.programming and not _device_programmed(dev)
        }
        self.since: SimTime | None = None if self.pending else start
        self.loss = 0.0
        self.reason_base = self.observation.loss_by_reason(start)
        self.reasons = dict(self.reason_base)

    def ready(self, state: NetworkState) -> bool:
        return not self.programming or all(
            _device_programmed(dev) for dev in state.devices.values()
        )

    def on_delta(self, time: SimTime, origin: Any, delta: StateDelta) -> None:
        changed = False
        if self.routing or self.programming:
            for name in delta.devices().keys:
                old, new = delta.old.devices.get(name), delta.new.devices.get(name)
                if self.routing and (
                    old is None
                    or new is None
                    or old.fibs != new.fibs
                    or old.scoped_fibs != new.scoped_fibs
                    or old.installed_eligibility != new.installed_eligibility
                ):
                    changed = True
                if self.programming:
                    if new is None or _device_programmed(new):
                        self.pending.discard(name)
                    else:
                        self.pending.add(name)
        if self.delivery:
            old, new = delta.old.placement, delta.new.placement
            if old is not new and (
                old is None
                or new is None
                or any(
                    (before := old.demands.get(name)) is None
                    or before.delivered != after.delivered
                    for name, after in new.demands.items()
                )
                or len(old.demands) != len(new.demands)
                or old.dropped_by_reason != new.dropped_by_reason
            ):
                changed = True
        if self.pending:
            self.since = None
        elif self.since is None or changed:
            self.since = max(time, self.start)
            self.loss = self.observation.phase.total_loss(self.since)
            self.reasons = self.observation.loss_by_reason(self.since)

    def transient(
        self, end: SimTime, converged: bool
    ) -> tuple[float, dict[str, float]]:
        loss = self.loss if converged else self.observation.phase.total_loss(end)
        reasons = self.reasons if converged else self.observation.loss_by_reason(end)
        return loss, {
            reason: value - self.reason_base.get(reason, 0.0)
            for reason, value in reasons.items()
        }

    def result(self, end: SimTime, exhausted: bool) -> tuple[str, SimTime | None]:
        if exhausted:
            return 'budget_exceeded', None
        routing_pending = self.programming and any(
            self.sim.pipeline.by_offset[kind].pending
            for kind in (derive.CARRIER, derive.LAG, derive.IGP, derive.FIB)
        )
        if (
            not routing_pending
            and self.since is not None
            and end > self.since
            and end >= _future(self.since, self.quiet, 'quiet')
        ):
            return 'converged', self.since
        return 'deadline_exceeded', None


class _Runner:
    """Bound all dispatched engine events, including NORMAL liveness timers.

    Advancing an empty clock consumes no synthetic event or budget. Observation
    leaves events at its end pending. Baseline preparation includes its endpoint.
    """

    def __init__(self, sim: Simulation, budget: int | None):
        self.sim, self.budget = sim, budget
        self.events = 0
        self.exhausted = False

    def until(self, deadline: SimTime, *, preparation: bool = False) -> None:
        env = self.sim.env
        observation: _StudyObservation = self.sim._study_observation  # type: ignore[attr-defined]
        while env.peek() < deadline or (preparation and env.peek() == deadline):
            if not observation.begun and env.peek() >= observation.integrals.start:
                observation.begin(self.sim)
            if self.budget is not None and self.events >= self.budget:
                self.exhausted = True
                return
            self.events += 1
            env.step()
        if not observation.begun and deadline >= observation.integrals.start:
            observation.begin(self.sim)
        env._now = deadline


class _StudyRegistry(LeaseRegistry):
    """Aggregate completed lease history instead of retaining every transition.

    The source API still materializes scheduled future faults; this bounds
    *past* history, independently of Timeline retention.
    """

    def __init__(self, sim: Simulation, start: SimTime, risk_groups: Any):
        super().__init__(sim, risk_groups=risk_groups)
        self.cursor, self.active = start, 0
        self.histogram: dict[int, float] = {}
        self.history.clear()

    def _sample(self) -> None:
        now = max(self.cursor, self.sim.env.now)
        dt = now - self.cursor
        if dt:
            self.histogram[self.active] = self.histogram.get(self.active, 0.0) + dt
        self.cursor, self.active = now, len(self.counts)
        self.history.clear()

    def acquire(self, entities: Any) -> int:
        token = super().acquire(entities)
        self._sample()
        return token

    def release(self, token: int) -> None:
        super().release(token)
        self._sample()

    def schedule(self, events: Iterable[FaultEvent], **options: Any) -> None:
        super().schedule(events, **options)
        self.trace.clear()

    def histogram_at(self, end: SimTime) -> dict[int, float]:
        result = dict(self.histogram)
        dt = max(0.0, end - self.cursor)
        if dt:
            result[self.active] = result.get(self.active, 0.0) + dt
        return result


@dataclass
class StudyResult:
    baseline: dict[str, Any]
    flow_results: list[dict[str, Any]]
    metadata: dict[str, Any] = field(default_factory=dict)
    sim: dict[str, Any] = field(default_factory=dict)
    costs: dict[str, Any] = field(default_factory=dict)
    """Wall costs, excluded from rows()/to_dict() for reproducible exports."""

    def to_dict(self) -> dict[str, Any]:
        """A detached JSON-safe snapshot of the study result.

        ``units`` states the units once for the whole record: flow amounts
        are rates, loss integrals are volumes and durations are times.
        """
        return deepcopy(
            {
                'units': _UNITS,
                'metadata': self.metadata,
                'data': {
                    'baseline': self.baseline,
                    'flow_results': self.flow_results,
                    'sim': {
                        **self.sim,
                        'policy_iterations': [
                            {
                                'failure_id': result['failure_id'],
                                'policies': result['data']
                                .get('sim', {})
                                .get('policies', []),
                            }
                            for result in self.flow_results
                        ],
                    },
                },
            }
        )

    def rows(self, *, events: bool = False) -> list[dict[str, Any]]:
        """Flow rows, or retained PolicyEvent/SidEvent rows with ``events=True``.

        Policy delivery is observed demand payload rate, in bit/s;
        validity/selection/programming come separately from the immutable tree.
        """
        if events:
            return [
                {
                    'failure_id': result['failure_id'],
                    'occurrence_count': result['occurrence_count'],
                    **deepcopy(row),
                }
                for result in self.flow_results
                for row in result['data'].get('sim', {}).get('timeline', [])
                if row['event'] in ('PolicyEvent', 'SidEvent')
            ]
        return [
            {
                'failure_id': result['failure_id'],
                'occurrence_count': result['occurrence_count'],
                **deepcopy(flow),
                **{
                    f'policy_{key}': deepcopy(value)
                    for key, value in flow['data'].get('policy', {}).items()
                },
            }
            for result in self.flow_results
            for flow in result['flows']
        ]

    def to_csv(self, path: str | Path, *, events: bool = False) -> None:
        """Write rows with sorted columns; structured cells contain JSON."""
        rows = self.rows(events=events)
        fields = sorted({key for row in rows for key in row})
        with Path(path).open('w', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(
                {
                    key: json.dumps(value, sort_keys=True)
                    if isinstance(value, (dict, list, tuple))
                    else value
                    for key, value in row.items()
                }
                for row in rows
            )


class _DeliveryIntegrals:
    """One pass over placement samples, with O(D) accumulator storage.

    A sample replaces the positive loss rates. These come from placement's
    discrete drop counts, so a small loss survives beside a large offer. Equal timestamps
    have zero measure, so only their final values affect the next interval.
    """

    def __init__(self, names: Iterable[str], start: SimTime) -> None:
        self.start = self.time = start
        self.loss = dict.fromkeys(names, 0.0)
        self.downtime = dict.fromkeys(self.loss, 0.0)
        self.shortfalls: dict[str, float] = {}

    def sample(
        self,
        time: SimTime,
        names: Iterable[str],
        losses: Iterable[tuple[str, float]],
    ) -> None:
        dt = max(0.0, time - self.time)
        if dt:
            for name, shortfall in self.shortfalls.items():
                self.loss[name] += shortfall * dt
                self.downtime[name] += dt
            self.time = time
        for name in names:
            self.loss.setdefault(name, 0.0)
            self.downtime.setdefault(name, 0.0)
        self.shortfalls = {name: rate for name, rate in losses if rate}

    def metrics(self, end: SimTime) -> dict[str, dict[str, float]]:
        dt = max(0.0, end - self.time)
        result = {}
        for name in self.loss:
            shortfall = self.shortfalls.get(name, 0.0)
            downtime = self.downtime[name] + (dt if shortfall else 0.0)
            result[name] = {
                'downtime': downtime,
                'unavailability': downtime / (end - self.start)
                if end > self.start
                else 0.0,
                'loss_integral': self.loss[name] + shortfall * dt,
            }
        return result

    def total_loss(self, end: SimTime) -> float:
        # Stability checkpoints need only the total, not detached per-demand rows.
        dt = max(0.0, end - self.time)
        return sum(self.loss.values(), 0.0) + sum(self.shortfalls.values(), 0.0) * dt


class _StudyObservation:
    """Streaming integrals survive event/record eviction without keeping roots."""

    def __init__(self, sim: Simulation, start: SimTime) -> None:
        self.integrals = _DeliveryIntegrals(
            sim.state.demands,
            start,
        )
        self.phase = self.integrals
        self.network = sim.network
        self.interval_root = sim.state
        self.interval_start = start
        self.interval_max = 0.0
        self.peak: dict[str, Any] | None = None
        self.last_fib_update: SimTime | None = None
        self.drop_reasons: set[str] = set()
        self.reason_rates: dict[str, float] = {}
        self.reason_loss: dict[str, float] = {}
        self.reason_time = start
        self.event_counts: Counter[str] = Counter()
        self.commits = self.rounds = 0
        self.last_round: tuple[SimTime, int] | None = None
        # Seed one logical observation baseline, independent of constructor
        # events that may already have been evicted by the time we attach.
        if sim.state.placement is not None:
            self.event_counts['PlacementEvent'] = 1
            self.commits = 1
        self.begun = False
        sim.timeline.on_record.append(self.on_record)
        self._placement(start, sim.state.placement)

    def begin(self, sim: Simulation) -> None:
        """Take the baseline at the observation boundary, after pre-window work."""
        self.begun = True
        self.peak = None
        self.interval_root = sim.state
        self.interval_start = self.integrals.start
        self.drop_reasons.clear()
        self._placement(self.integrals.start, sim.state.placement)

    def on_record(self, record: Record, events: list[Event]) -> None:
        if record.time >= self.integrals.start:
            self.commits += 1
            self.event_counts.update(type(event).__name__ for event in events)
            key = (record.time, record.round)
            if record.origin.kind == 'stage' and key != self.last_round:
                self.rounds += 1
                self.last_round = key
        for event in events:
            if isinstance(event, PlacementEvent):
                self._sample(
                    event.time,
                    event.demand_offered,
                    event.demand_lost,
                    dict(event.dropped),
                    event.max_utilization,
                )
            elif isinstance(event, FibEvent) and record.time >= self.integrals.start:
                self.last_fib_update = record.time

    def close_interval(self, end: SimTime) -> None:
        time, root = self.interval_start, self.interval_root
        if not self.begun or end <= time:
            return
        self.drop_reasons.update(self.reason_rates)
        if self.peak is not None and self.interval_max <= self.peak['utilization']:
            return
        report = root.placement
        if report is None:
            return
        best = -1.0
        directions = []
        for lid, wire in root.links.sorted_items():
            if not wire.oper.state:
                continue
            a, b = wire.a, wire.b
            if any(
                not root.devices[dev].config.enabled
                or root.devices[dev].config.excluded
                or root.devices[dev].interfaces[iface].config.admin != AdminState.UP
                for dev, iface in (a, b)
            ):
                continue
            unavailable = wire.config.dropped | wire.config.excluded
            for direction, endpoint in enumerate((a, b)):
                edge = 2 * wire.index + direction
                if unavailable & (1 << direction) or report.capacity[edge] <= 0:
                    continue
                value = report.carried[edge] / report.capacity[edge]
                if value > best:
                    best, directions = value, []
                if value == best:
                    directions.append({'link': lid, 'from': endpoint[0]})
        if directions and (self.peak is None or best > self.peak['utilization']):
            self.peak = {'utilization': best, 'time': time, 'directions': directions}

    def _sample(
        self,
        time: SimTime,
        offers: Iterable[tuple[str, float]],
        losses: Iterable[tuple[str, float]],
        reasons: dict[str, float],
        upper_utilization: float,
    ) -> None:
        self.close_interval(time)
        self.interval_start = max(time, self.interval_start)
        self.interval_root = self.network.state
        self.interval_max = upper_utilization
        names = tuple(name for name, _ in offers)
        losses = tuple(losses)
        self.integrals.sample(time, names, losses)
        if self.phase is not self.integrals:
            self.phase.sample(time, names, losses)
        dt = max(0.0, time - self.reason_time)
        for reason, rate in self.reason_rates.items():
            self.reason_loss[reason] = self.reason_loss.get(reason, 0.0) + rate * dt
        self.reason_time = max(time, self.reason_time)
        self.reason_rates = reasons

    def loss_by_reason(self, end: SimTime) -> dict[str, float]:
        dt = max(0.0, end - self.reason_time)
        return {
            reason: self.reason_loss.get(reason, 0.0)
            + self.reason_rates.get(reason, 0.0) * dt
            for reason in sorted(self.reason_loss.keys() | self.reason_rates.keys())
        }

    def _placement(self, time: SimTime, report: Any) -> None:
        demands = report.demands if report is not None else {}
        self._sample(
            time,
            tuple((name, result.offered) for name, result in demands.items()),
            tuple(
                (name, result.lost) for name, result in demands.items() if result.drops
            ),
            dict(report.dropped_by_reason) if report else {},
            report.max_utilization() if report else 0.0,
        )

    def start_phase(self, time: SimTime) -> None:
        self.phase = _DeliveryIntegrals(self.integrals.loss, time)
        self.phase.sample(time, (), self.integrals.shortfalls.items())


def _drop_reasons(network: Network) -> dict[str, float]:
    report = network.placement
    return dict(report.dropped_by_reason.sorted_items()) if report is not None else {}


def _default_events(keep: Mapping[str, Any]) -> int | None:
    """Series and exported rows come from retained events: asking for them
    selects full event history unless ``events`` is given explicitly."""
    return None if keep.get('arrays') or keep.get('timeline') else 100_000


class Study:
    def __init__(
        self, network: Network, *, keep: Mapping[str, Any] | None = None
    ) -> None:
        # Freeze the baseline on a private fork; never bind or modify the caller.
        self.network = network.fork()
        self.network.converge()
        self.keep = dict(keep or {})
        unknown = self.keep.keys() - {
            'roots',
            'deltas',
            'arrays',
            'reports',
            'timeline',
            'events',
            'records',
        }
        if unknown:
            raise ValueError(f'unknown keep options: {sorted(unknown)}')
        self.risk_groups = resolve_groups(
            getattr(network, 'netlab_sim_risk_groups', {})
        )
        # Many demands share a destination. Cache only baseline address strings;
        # iteration-specific demands use a fallback without growing this cache.
        self._addresses = {
            (demand.af, demand.dst): str(to_address(demand.dst, demand.af))
            for demand in self.network.state.demands.values()
        }

    def describe(
        self,
        *,
        event_rate: float | None = None,
        duration: float | None = None,
    ) -> Workload:
        """Count the frozen baseline; event rate/duration are declared, not guessed."""
        for name, value in (('event_rate', event_rate), ('duration', duration)):
            if value is not None:
                _nonnegative(value, name)
        state = self.network.state
        prefixes: set[tuple[int, int, int]] = set()
        rows = 0
        for dev in state.devices.values():
            for af, rib in dev.ribs.items():
                for shard in rib.shards.values():
                    rows += len(shard)
                    prefixes.update((af, key[0], key[1]) for key in shard)
        retention = {
            'roots': 0,
            'deltas': 0,
            'arrays': False,
            'reports': False,
            'timeline': False,
            'events': _default_events(self.keep),
            'records': 10_000,
            **self.keep,
        }
        return Workload(
            len(state.devices),
            len(state.links),
            len(prefixes),
            rows,
            len(state.demands),
            len(state.placement.classes) if state.placement else 0,
            len(self.network.agents),
            len(state.transport.connections) if state.transport else 0,
            event_rate,
            duration,
            tuple(sorted(retention.items())),
        )

    def _simulation(self, start: SimTime = 0.0, *, warmup: float = 0.0) -> Simulation:
        network = self.network.fork()
        if network.agents and network.state.transport is not None:
            # Runtime queues/connections cannot be restored from a model fork.
            # Leave agent nodes intact: Simulation calls AgentRuntime.restart_all
            # to assign new generations before initial convergence, without purging.
            network.update(
                lambda state: replace(state, transport=None), origin='study_restart'
            )
        sim = Simulation(
            Environment(initial_time=-float(warmup) if warmup else 0.0),
            network,
            keep_roots=self.keep.get('roots', 0),
            keep_deltas=self.keep.get('deltas', 0),
            keep_arrays=self.keep.get('arrays', False),
            keep_reports=self.keep.get('reports', False),
            keep_events=self.keep.get('events', _default_events(self.keep)),
            keep_records=self.keep.get('records', 10_000),
        )
        sim._study_observation = _StudyObservation(sim, start)  # type: ignore[attr-defined]
        return sim

    def _baseline(
        self, start: SimTime, warmup: float, event_budget: int | None
    ) -> tuple[dict[str, Any], float, int]:
        """Export fault-free preparation, retaining no runtime in the result.

        Oracle baselines need only the already converged tree. Agent baselines
        get their own preparation budget, equal to an iteration's allowance.
        Complete means the requested schedule finished, not protocol convergence.
        """
        if not self.network.agents:
            return self._record(self.network, FailureSet()), 0.0, 0
        sim = self._simulation(start=start, warmup=warmup)
        runner = _Runner(sim, event_budget)
        seconds, warmed = self._warmup(sim, runner, warmup)
        if not runner.exhausted:
            runner.until(start, preparation=True)
        record = self._record(sim.network, FailureSet())
        record['data']['sim'].update(
            baseline_complete=not runner.exhausted,
            preparation_status='budget_exceeded' if runner.exhausted else 'complete',
            preparation_end=sim.env.now,
            preparation_deadline=start,
            engine_events=runner.events,
            warmup_events=warmed,
        )
        return record, seconds, warmed

    def _record(self, network: Network, failures: FailureSet) -> dict[str, Any]:
        report = network.placement
        flows = []
        policies = policy_status(network.state)
        policy_by_key = {
            (row['device'], row['color'], row['endpoint']): row for row in policies
        }
        for name, demand in network.state.demands.sorted_items():
            result = report.demands[name]
            offered = result.offered
            dropped = result.lost
            placed = result.delivered
            destination = self._addresses.get((demand.af, demand.dst))
            if destination is None:
                destination = str(to_address(demand.dst, demand.af))
            flows.append(
                {
                    'source': demand.source,
                    'destination': destination,
                    'priority': demand.priority,
                    'offered': offered,
                    'delivered': placed,
                    'lost': dropped,
                    'data': {
                        'demand_id': name,
                        'excused': result.excused,
                        **(
                            {
                                'policy': deepcopy(
                                    policy_by_key.get(
                                        (
                                            demand.source,
                                            demand.steer.color,
                                            str(IPv6Address(demand.steer.endpoint)),
                                        ),
                                        {},
                                    )
                                )
                            }
                            if demand.steer is not None
                            else {}
                        ),
                    },
                }
            )
        total = sum(f['offered'] for f in flows)
        placed = sum(f['delivered'] for f in flows)
        return {
            'failure_id': failures.failure_id,
            'failure_state': {
                'excluded_nodes': list(failures.excluded_nodes),
                'excluded_links': list(failures.excluded_links),
            },
            'occurrence_count': failures.occurrence_count,
            'flows': flows,
            'summary': {
                'total_offered': total,
                'total_delivered': placed,
                'overall_ratio': placed / total if total else 1.0,
                'lossy_flows': sum(f['lost'] > 0 for f in flows),
                'num_flows': len(flows),
            },
            'data': {'sim': {'policies': policies}},
        }

    def _metrics(
        self,
        sim: Simulation,
        registry: LeaseRegistry,
        start: SimTime,
        end: SimTime,
    ) -> dict[str, Any]:
        observation: _StudyObservation | None = getattr(sim, '_study_observation', None)
        if observation is not None:
            integrals = observation.integrals
        else:
            integrals = _DeliveryIntegrals(
                self.network.state.demands,
                start,
            )
            for sample in sim.timeline.placement_events():
                if sample.time > end:
                    break
                integrals.sample(
                    sample.time,
                    (name for name, _ in sample.demand_offered),
                    sample.demand_lost,
                )
        per_demand = integrals.metrics(end)
        histogram: dict[int, float] = {}
        cursor, active = start, 0
        for time, count in registry.history:
            if time <= start:
                active = count
                continue
            if time > end:
                break
            histogram[active] = histogram.get(active, 0.0) + time - cursor
            cursor, active = time, count
        histogram[active] = histogram.get(active, 0.0) + end - cursor
        if isinstance(registry, _StudyRegistry):
            histogram = registry.histogram_at(end)
        histogram = {k: v for k, v in sorted(histogram.items()) if v > 0}
        counts = (
            observation.event_counts
            if observation is not None
            else Counter(type(event).__name__ for event in sim.timeline.events)
        )
        if observation is not None:
            observation.close_interval(end)
        peak = observation.peak if observation is not None else None
        extras: dict[str, Any] = {
            'start': start,
            'end': end,
            'loss_integral': sum(v['loss_integral'] for v in per_demand.values()),
            'per_demand': per_demand,
            'concurrent_failure_histogram': {str(k): v for k, v in histogram.items()},
            'event_counts': dict(sorted(counts.items())),
            'commits': observation.commits
            if observation is not None
            else len(sim.timeline.records) + sim.timeline.dropped_records,
            'rounds': observation.rounds
            if observation is not None
            else len(
                {
                    (r.time, r.round)
                    for r in sim.timeline.records
                    if r.origin.kind == 'stage'
                }
            ),
            'lost_by_reason': observation.loss_by_reason(end)
            if observation is not None
            else {},
            'dropped_events': sim.timeline.dropped_events,
            'dropped_records': sim.timeline.dropped_records,
            'fault_events': registry.fault_events
            if isinstance(registry, _StudyRegistry)
            else sum(start <= event.start <= end for event in registry.trace),
            'drop_reasons': _drop_reasons(sim.network),
            'observed_drop_reasons': sorted(
                observation.drop_reasons
                if observation is not None
                else {
                    reason
                    for event in sim.timeline.placement_events()
                    for reason, _ in event.dropped
                }
            ),
            'peak': peak,
            'max_utilization': (peak['utilization'] if peak is not None else None)
            if observation is not None
            else max(
                (e.max_utilization for e in sim.timeline.placement_events()),
                default=0.0,
            ),
        }
        # Failed links may have zero capacity; keep JSON strictly finite.
        import math

        if extras['max_utilization'] is not None and not math.isfinite(
            extras['max_utilization']
        ):
            extras['max_utilization'] = None
        if self.keep.get('arrays', False):
            extras['utilization_series'] = {
                str(edge): [
                    [time, value if math.isfinite(value) else None]
                    for time, value in sim.timeline.utilization_series(edge)
                ]
                for edge in range(
                    sim.network.placement.edge_count
                    if sim.network.placement is not None
                    else 0
                )
            }
        if self.keep.get('timeline', False):
            # Placement row() deliberately omits bulk arrays/reports.
            extras['timeline'] = sim.timeline.rows()
        return extras

    def iterations(
        self,
        draws: Iterable[FailureSet],
        *,
        t0: float = 1.0,
        horizon: float = 1.0,
        restore: bool = True,
        parallelism: int = 1,
        warmup: float = 0.0,
        event_budget: int | None = None,
        stability: Stability | str | None = None,
        quiet: float = 0.0,
    ) -> StudyResult:
        """Observe failures independently, optionally followed by recovery.

        The failure, and the recovery when ``restore`` is set, are each observed
        over a half-open window of ``horizon`` seconds. The iteration's event
        budget covers warm-up, pre-failure, observation and recovery. Exhausting
        it can shorten the window.

        Warm-up runs [-warmup, 0], then the failure is at t0. Agents always
        get a fresh runtime; Simulation restarts initialized nodes with fresh
        generations and retains client rows until synchronization.
        A model fork is not a warm protocol restart. Wall warm-up cost lives in
        result.costs; deterministic warmup_events also appears in iteration metrics.
        The agent baseline uses a separate fault-free runtime through t0 with
        the same preparation budget; its warm-up is included in result.costs.
        baseline.data.sim.baseline_complete is false if preparation exhausts
        that budget. Oracle baselines use the converged tree without a runtime.

        Stability is checked over the *final* quiet interval of each full
        observation window; liveness events do not restart it. None selects
        'all'. converged_at is always the beginning of an observed quiet
        interval, never the last commit.
        """
        if parallelism != 1:
            raise ValueError('only serial parallelism=1 is supported')
        _nonnegative(t0, 't0')
        kind = _window_options(warmup, event_budget, stability, quiet)
        deadline = _future(t0, horizon, 'horizon')
        if deadline == t0:
            raise ValueError('horizon must be > 0')
        _future(t0, quiet, 'quiet')
        unique: dict[tuple[tuple[str, ...], tuple[str, ...]], FailureSet] = {}
        for draw in draws:
            draw = draw.resolve(self.risk_groups)
            identity = draw.excluded_nodes, draw.excluded_links
            old = unique.get(identity)
            unique[identity] = FailureSet(
                draw.excluded_nodes,
                draw.excluded_links,
                occurrence_count=draw.occurrence_count
                + (old.occurrence_count if old else 0),
            )
        records = []
        baseline, warmup_time, warmup_events = self._baseline(t0, warmup, event_budget)
        baseline_complete = baseline['data']['sim'].get('baseline_complete', True)
        for draw in unique.values():
            sim = (
                self._simulation(start=t0, warmup=warmup)
                if warmup
                else self._simulation(start=t0)
            )
            runner = _Runner(sim, event_budget)
            elapsed, warmed = self._warmup(sim, runner, warmup)
            warmup_time += elapsed
            warmup_events += warmed
            registry = _StudyRegistry(sim, t0, self.risk_groups)
            sim._failure_registry = registry
            tokens: list[int] = []
            sim.at(
                t0,
                lambda draw=draw, tokens=tokens, registry=registry: tokens.append(
                    registry.acquire(draw.entities)
                ),
            )
            window = _StabilityWindow(sim, t0, kind, quiet)
            sim.network.on_delta.append(window.on_delta)
            if baseline_complete and not runner.exhausted:
                runner.until(deadline)
            status, converged_at = window.result(sim.env.now, runner.exhausted)
            if not baseline_complete:
                status, converged_at = 'budget_exceeded', None
            observation: _StudyObservation = sim._study_observation  # type: ignore[attr-defined]
            # The failure must actually have occurred before claiming convergence.
            if not tokens and status == 'converged':
                status, converged_at = 'deadline_exceeded', None
            record = self._record(sim.network, draw)
            failure_drops = _drop_reasons(sim.network)
            transient_loss, transient_reasons = window.transient(
                sim.env.now, status == 'converged'
            )
            recovery_time = recovery_status = recovery_converged_at = None
            sim.network.on_delta.remove(window.on_delta)
            if restore and tokens and not runner.exhausted:
                recovery_start = sim.env.now
                observation.start_phase(recovery_start)
                recovery = _StabilityWindow(sim, recovery_start, kind, quiet)
                sim.network.on_delta.append(recovery.on_delta)
                sim.at(
                    recovery_start,
                    lambda registry=registry, token=tokens[0]: registry.release(token),
                )
                runner.until(_future(recovery_start, horizon, 'horizon'))
                recovery_status, recovery_converged_at = recovery.result(
                    sim.env.now, runner.exhausted
                )
                recovery_time = (
                    None
                    if recovery_converged_at is None
                    else recovery_converged_at - recovery_start
                )
                recovery_loss, recovery_reasons = recovery.transient(
                    sim.env.now, recovery_status == 'converged'
                )
                transient_loss += recovery_loss
                for reason, value in recovery_reasons.items():
                    transient_reasons[reason] = (
                        transient_reasons.get(reason, 0.0) + value
                    )
                if recovery_status == 'budget_exceeded':
                    status = recovery_status
                elif status == 'converged' and recovery_status != 'converged':
                    status = recovery_status
            extras = self._metrics(sim, registry, t0, max(t0, sim.env.now))
            if not baseline_complete:
                extras['per_demand'] = {}
            extras.update(
                status=status,
                horizon=horizon,
                quiet=quiet,
                baseline_complete=baseline_complete,
                last_fib_update=observation.last_fib_update,
                converged_at=converged_at,
                convergence_time=None if converged_at is None else converged_at - t0,
                recovery_convergence_time=recovery_time,
                recovery_status=recovery_status,
                recovery_converged_at=recovery_converged_at,
                transient_loss=transient_loss,
                transient_loss_by_reason=dict(sorted(transient_reasons.items())),
                drop_reasons=failure_drops,
                fault_events=int(bool(tokens)),
                engine_events=runner.events,
                warmup_events=warmed,
                observation_end=sim.env.now,
            )
            record['data']['sim'].update(extras)
            records.append(record)
        return StudyResult(
            baseline,
            records,
            {
                'mode': 'iterations',
                'iterations': sum(d.occurrence_count for d in unique.values()),
                'unique_patterns': len(unique),
                'parallelism': 1,
                'horizon': horizon,
            },
            costs={'warmup_time': warmup_time, 'warmup_events': warmup_events},
        )

    @staticmethod
    def _warmup(sim: Simulation, runner: _Runner, warmup: float) -> tuple[float, int]:
        if not warmup:
            return 0.0, 0
        before = perf_counter()
        runner.until(0.0, preparation=True)
        return perf_counter() - before, runner.events

    def process(
        self,
        source: Process | Schedule,
        horizon: float,
        *,
        warmup: float = 0.0,
        event_budget: int | None = None,
        stability: Stability | str | None = None,
        quiet: float = 0.0,
        maintenance: Iterable[Plan] | Mapping[Plan, Mapping[str, int]] = (),
        gate: Gate | None = None,
    ) -> StudyResult:
        """Observe [0, horizon), after optional [-warmup, 0] warm-up.

        Schedule/Process times remain relative to zero. Report terminal-window
        stability; future failures/repairs are never drained past the deadline.
        Costs are separate from deterministic exports, as for iterations().
        Agent baseline preparation ends at zero, before any scheduled faults,
        with its own event budget and warm-up cost, as for iterations().
        """

        def run(plans: tuple[Plan, ...], callback: Gate | None) -> StudyResult:
            return self._process(
                source,
                horizon,
                plans,
                callback,
                warmup=warmup,
                event_budget=event_budget,
                stability=stability,
                quiet=quiet,
            )

        if not isinstance(maintenance, Mapping):
            return run(tuple(maintenance), gate)
        plans = plans_by_name(maintenance)
        for plan in plans.values():
            selection = maintenance[plan]
            if selection != {'any': 1} or type(selection['any']) is not int:
                raise ValueError(f'only {{any: 1}} is supported for plan {plan.name!r}')
        runs = []
        for plan in sorted(plans.values(), key=lambda plan: plan.name):
            for work in sorted(plan.works, key=lambda work: work.name):
                result = run((Plan(plan.name, (work,)),), None)
                result.flow_results[0]['work'] = {'plan': plan.name, 'name': work.name}
                runs.append(result)
        if not runs:
            empty = run((), None)
            return StudyResult(empty.baseline, [], empty.metadata, costs=empty.costs)
        return StudyResult(
            runs[0].baseline,
            [run.flow_results[0] for run in runs],
            {**runs[0].metadata, 'maintenance': 'each'},
            costs={key: sum(run.costs[key] for run in runs) for key in runs[0].costs},
        )

    def _process(
        self,
        source: Process | Schedule,
        horizon: float,
        plans: tuple[Plan, ...],
        gate: Gate | None,
        *,
        warmup: float,
        event_budget: int | None,
        stability: Stability | str | None,
        quiet: float,
    ) -> StudyResult:
        _nonnegative(horizon, 'horizon')
        if horizon == 0:
            raise ValueError('horizon must be > 0')
        kind = _window_options(warmup, event_budget, stability, quiet)
        _future(0.0, quiet, 'quiet')
        baseline, baseline_time, baseline_events = self._baseline(
            0.0, warmup, event_budget
        )
        baseline_complete = baseline['data']['sim'].get('baseline_complete', True)
        sim = self._simulation(warmup=warmup) if warmup else self._simulation()
        runner = _Runner(sim, event_budget)
        seconds, warmed = self._warmup(sim, runner, warmup)
        registry = _StudyRegistry(sim, 0.0, self.risk_groups)
        sim._failure_registry = registry
        sim.failures(source, horizon, risk_groups=self.risk_groups)
        executor = Maintenance(registry, plans, horizon, gate) if plans else None
        window = _StabilityWindow(sim, 0.0, kind, quiet)
        sim.network.on_delta.append(window.on_delta)
        refusal = None
        if baseline_complete and not runner.exhausted:
            try:
                runner.until(horizon)
            except GateRefused as error:
                refusal = error.details
        status, converged_at = window.result(sim.env.now, runner.exhausted)
        if not baseline_complete:
            status, converged_at = 'budget_exceeded', None
        elif refusal is not None:
            status, converged_at = 'gate_refused', None
        end = max(0.0, sim.env.now)
        extras = self._metrics(sim, registry, 0.0, end)
        if not baseline_complete:
            extras['per_demand'] = {}
        transient_loss, transient_reasons = window.transient(end, status == 'converged')
        extras.update(
            status=status,
            horizon=horizon,
            quiet=quiet,
            baseline_complete=baseline_complete,
            last_fib_update=window.observation.last_fib_update,
            converged_at=converged_at,
            convergence_time=converged_at,
            engine_events=runner.events,
            warmup_events=warmed,
            observation_end=sim.env.now,
            transient_loss=transient_loss,
            transient_loss_by_reason=transient_reasons,
        )
        if executor is not None:
            extras['maintenance'] = executor.result(end)
        if refusal is not None:
            extras['gate_refusal'] = refusal
        failures = FailureSet(
            tuple(n for k, n in registry.counts if k == 'device'),
            tuple(n for k, n in registry.counts if k == 'link'),
        )
        terminal = self._record(sim.network, failures)
        terminal['data']['sim'].update(extras)
        return StudyResult(
            baseline,
            [terminal],
            {
                'mode': 'process',
                'horizon': horizon,
                'seed': source.seed if isinstance(source, Process) else None,
            },
            extras,
            costs={
                'warmup_time': baseline_time + seconds,
                'warmup_events': baseline_events + warmed,
            },
        )
