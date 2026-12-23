"""The coordinator: kinds, rounds and stage events.

The engine heap orders events by ``(time, priority, eid)``; it knows
nothing about dependencies. The coordinator turns kind priorities into
**rounds**: a round at time ``t`` is the set of kind runs scheduled at
``t`` before its ``ROUND_END`` sentinel. Work for a higher band that has
not run yet joins the active round; work at or below the round's visited
band frontier joins the successor round at the same time. Work due later
belongs to that later time. Every round counts against a convergence limit.
"""

from __future__ import annotations

import dataclasses
from heapq import heapify, heappop, heappush
from typing import Any, Callable, Iterable

from netlab_sim import _core as core
from netlab_sim._model import derive
from netlab_sim._model.domains import endpoint_eligibility
from netlab_sim._model.igp import learned_changed, oracle_igp
from netlab_sim._model.interfaces import EthernetNode, LoopbackNode, PortChannelNode
from netlab_sim._model.network import mark_published, published_failure
from netlab_sim._model.routing import ResolutionPolicy, routes_use_ports
from netlab_sim._model.state import DeviceState, NetworkState, StateDelta, diff_pmap

ROUND_END = core.DEFERRED + 8

COALESCE = 1
DEBOUNCE = 2

KIND_NAMES = {
    derive.CARRIER: 'carrier',
    derive.LAG: 'lag',
    derive.L3: 'l3',
    derive.IGP: 'igp',
    derive.AGENT: 'agent',
    derive.FIB: 'fib',
    derive.TRANSPORT: 'transport',
    derive.PLACEMENT: 'placement',
}


class ConvergenceError(RuntimeError):
    def __init__(
        self, time: core.SimTime, rounds: int, last_origins: tuple[Any, ...]
    ) -> None:
        super().__init__(f'{rounds} rounds at t={time}; last origins {last_origins}')
        self.time = time
        self.rounds = rounds
        self.last_origins = last_origins


class StageEvent(core.Event):
    """A pre-triggered event scheduled at a band priority (the pattern
    ``run(until)`` uses); ``callbacks`` run the coordinator."""

    __slots__ = ('kind', 'target', 'generation')

    def __init__(
        self,
        env: core.Environment,
        priority: int,
        delay: core.SimTime,
        callback: Callable[[core.Event], None],
        kind: int,
        target: core.SimTime,
        generation: int,
    ) -> None:
        self.env = env
        self.callbacks: list[core.EventCallback] | None = [callback]
        self._triggered = True
        self._value: Any = None
        self._ok = True
        self._defused = False
        self.kind = kind
        self.target = target
        self.generation = generation
        env.schedule(self, priority, delay)


def _check_delay(delay: core.SimTime) -> core.SimTime:
    if not (delay >= 0) or delay == float('inf'):
        raise ValueError(f'delay must be finite and non-negative, got {delay!r}')
    return delay


class Kind:
    """One band: pending work per entity plus the derivation to run."""

    def __init__(
        self,
        offset: int,
        mode: int,
        run: Callable[[NetworkState, core.SimTime, list[Any]], NetworkState],
        affected: Callable[[StateDelta, NetworkState], set[Any]],
        delay: Callable[[NetworkState, Any], core.SimTime] | None = None,
        *,
        after_run: Callable[[core.SimTime, list[Any]], None] | None = None,
        park_retries: bool = False,
        keep_deadline: bool = False,
    ) -> None:
        self.offset = offset
        self.priority = core.DEFERRED + offset
        self.name = KIND_NAMES[offset]
        self.mode = mode
        self.run = run
        self.affected = affected
        self.delay = delay
        # AGENT publication hook: also called when an observer raises after commit.
        self.after_run = after_run
        self.keep_deadline = keep_deadline
        self.pending: dict[Any, tuple[core.SimTime, int]] = {}
        """entity → (deadline, ticket), authoritative over the lazy heap."""
        self._heap: list[tuple[core.SimTime, int, Any]] = []
        self._ticket = 0  # per-kind, independent of round generations
        self.retryable: dict[core.SimTime, dict[Any, int]] = {}
        # AGENT receipts retain their captured run outside runnable work until
        # explicit retry. In particular, heap compaction must not restore them.
        self.parked: dict[Any, tuple[core.SimTime, int]] | None = (
            {} if park_retries else None
        )

    def _park_retry(
        self, entity: Any, deadline: core.SimTime, ticket: int | None = None
    ) -> None:
        assert self.parked is not None
        if ticket is None:
            self._ticket += 1
            ticket = self._ticket
        self.pending.pop(entity, None)
        self.parked[entity] = (deadline, ticket)

    def _enqueue(self, entity: Any, deadline: core.SimTime) -> None:
        self._ticket += 1
        self.pending[entity] = (deadline, self._ticket)
        # Unique tickets also prevent comparisons between unlike entity types.
        heappush(self._heap, (deadline, self._ticket, entity))
        self._compact()

    def _compact(self) -> None:
        # Each live pending entry has exactly one matching heap entry. Rebuild
        # only when stale entries outnumber live ones, amortizing the scan.
        if len(self._heap) > 2 * len(self.pending):
            self._heap = [(t, ticket, e) for e, (t, ticket) in self.pending.items()]
            heapify(self._heap)
        # This bounds only this kind's heap. Stale StageEvents stay in the
        # engine queue until consumed; generation and pending-deadline checks
        # make them harmless. Do not remove their scheduled/ROUND_END keys here.

    def _claim_due(
        self, now: core.SimTime, successor: set[Any] | None = None
    ) -> dict[Any, tuple[core.SimTime, int]]:
        claimed: dict[Any, tuple[core.SimTime, int]] = {}
        deferred: list[tuple[core.SimTime, int, Any]] = []
        while self._heap and self._heap[0][0] <= now:
            deadline, ticket, entity = heappop(self._heap)
            pending = self.pending.get(entity)
            if pending is None or pending[1] != ticket:
                continue
            # Retrying a failed batch must not claim fresh successor work.
            # Set these entries aside so they cannot hide an eligible ticket
            # behind them in the heap; preserve their deadlines and tickets.
            if successor is not None and entity in successor:
                deferred.append((deadline, ticket, entity))
                continue
            claimed[entity] = self.pending.pop(entity)
        for entry in deferred:
            heappush(self._heap, entry)
        self._compact()
        return claimed


class Pipeline:
    def __init__(
        self,
        env: core.Environment,
        network: Any,
        kinds: list[Kind],
        *,
        max_rounds_per_timestamp: int = 10_000,
        on_settled: Callable[[core.SimTime], None] | None = None,
    ) -> None:
        self.env = env
        self.network = network
        self.kinds = sorted(kinds, key=lambda k: k.priority)
        self.by_offset = {k.offset: k for k in self.kinds}
        self.max_rounds = max_rounds_per_timestamp
        self.on_settled = on_settled
        # Per-time round bookkeeping.
        self.round_time: core.SimTime | None = None
        self.round_gen: int = 0
        self.rounds_at_time: int = 0
        self.ran_this_round: set[int] = set()
        self._round_frontier = -1
        self.successor: dict[int, set[Any]] = {}
        self.scheduled: set[tuple[int, core.SimTime, int]] = set()
        self.round_end_scheduled: dict[core.SimTime, int] = {}
        self.last_origins: list[Any] = []
        self.suspended = False

    # -- dispatch from deltas -----------------------------------------------

    def on_delta(self, time: core.SimTime, origin: Any, delta: StateDelta) -> None:
        if self.suspended:
            return
        state = self.network.state
        for kind in self.kinds:
            entities = kind.affected(delta, state)
            if entities:
                self.mark(kind, entities, time, state)

    def mark(
        self,
        kind: Kind,
        entities: set[Any],
        now: core.SimTime,
        state: NetworkState | None = None,
    ) -> None:
        st: NetworkState = self.network.state if state is None else state
        for entity in sorted(entities, key=repr):
            delay = (
                _check_delay(kind.delay(st, entity)) if kind.delay is not None else 0
            )
            self.schedule_entity(kind, entity, now + (delay or 0), now)

    def schedule_entity(
        self, kind: Kind, entity: Any, target: core.SimTime, now: core.SimTime
    ) -> None:
        if kind.parked is not None and entity in kind.parked:
            return  # fresh causes cannot retry an AGENT's captured receipt
        target = max(target, now)
        existing = kind.pending.get(entity)
        if kind.mode == COALESCE:
            if existing is not None and (kind.keep_deadline or existing[0] <= target):
                return  # joins the pending run
        else:
            if existing is not None and existing[0] == target:
                return
        kind._enqueue(entity, target)
        if target > now:
            self._ensure_event(kind, target, generation=0)
            return
        # Only forward work joins this round, even if a lower band never ran.
        # Retain the frontier between runs for interleaved NORMAL/URGENT events.
        if self.round_time == now and kind.offset <= self._round_frontier:
            self.successor.setdefault(kind.offset, set()).add(entity)
            return
        self._ensure_event(kind, now, self._generation_for(now))

    def round_open(self, time: core.SimTime) -> bool:
        """Whether a round at *time* is still going to end (``ROUND_END`` pending)."""
        return (
            self.round_time == time
            and self.round_end_scheduled.get(time) == self.round_gen
        )

    def round_of(self, time: core.SimTime) -> int:
        """Round index of a delta committed at *time* (0 for the first round)."""
        return self.round_gen if self.round_time == time else 0

    def _generation_for(self, time: core.SimTime) -> int:
        if self.round_time != time:
            self.round_time = time
            self.round_gen = 0
            self.rounds_at_time = 0
            self.ran_this_round = set()
            self._round_frontier = -1
            self.successor = {}
        return self.round_gen

    def _ensure_event(self, kind: Kind, target: core.SimTime, generation: int) -> None:
        key = (kind.offset, target, generation)
        if key in self.scheduled:
            return
        self.scheduled.add(key)
        StageEvent(
            self.env,
            kind.priority,
            target - self.env.now,
            self._run_kind,
            kind.offset,
            target,
            generation,
        )
        if (
            target not in self.round_end_scheduled
            or self.round_end_scheduled[target] < generation
        ):
            self.round_end_scheduled[target] = generation
            StageEvent(
                self.env,
                ROUND_END,
                target - self.env.now,
                self._round_end,
                -1,
                target,
                generation,
            )

    # -- running -------------------------------------------------------------

    def _run_kind(self, event: core.Event) -> None:
        assert isinstance(event, StageEvent)
        now = self.env.now
        gen = self._generation_for(now)
        self.scheduled.discard((event.kind, event.target, event.generation))
        if event.generation != gen:
            return  # stale generation
        kind = self.by_offset[event.kind]
        # Claim before running: a cause raised by this very commit (the kind
        # re-dirtying itself) must create fresh work for the successor round.
        # ROUND_END clears successor eligibility when the next round opens.
        claimed = kind._claim_due(now, self.successor.get(kind.offset))
        due = sorted(claimed, key=repr)
        # A retry can revisit an earlier band without moving the frontier back.
        self._round_frontier = max(self._round_frontier, kind.offset)
        self.ran_this_round.add(kind.offset)
        if not due:
            return
        self.last_origins.append((kind.name, now, gen))
        self.last_origins = self.last_origins[-8:]
        published = False
        try:
            try:
                self.network.update(
                    lambda state: kind.run(state, now, due), ('kind', kind.name, gen)
                )
            except Exception as observer_error:
                published = published_failure(observer_error)
                if published and kind.after_run is not None:
                    try:
                        kind.after_run(now, due)
                    except Exception as finalization_error:
                        raise ExceptionGroup(
                            'publication observers and finalization failed',
                            [observer_error, finalization_error],
                        ) from None
                raise
            published = True
            if kind.after_run is not None:
                kind.after_run(now, due)
        except Exception as error:
            if published or published_failure(error):
                mark_published(error)
                # Published: the claimed work is consumed exactly once; an
                # observer failure is reported but never re-executes the run.
                raise
            if kind.parked is not None:
                for e in due:
                    kind._park_retry(e, *claimed[e])
                kind._compact()
                self.successor.get(kind.offset, set()).difference_update(due)
                raise
            retryable = kind.retryable.setdefault(now, {})
            for e in due:
                deadline, ticket = claimed[e]
                if e not in kind.pending:
                    kind.pending[e] = (deadline, ticket)
                    heappush(kind._heap, (deadline, ticket, e))
                retryable[e] = ticket
            raise

    def _round_end(self, event: core.Event) -> None:
        assert isinstance(event, StageEvent)
        now = self.env.now
        if event.generation != self.round_gen or self.round_time != now:
            return
        self.rounds_at_time += 1
        if self.rounds_at_time > self.max_rounds:
            raise ConvergenceError(now, self.rounds_at_time, tuple(self.last_origins))
        successor = self.successor
        if successor:
            self.round_gen += 1
            self.ran_this_round = set()
            self._round_frontier = -1
            self.successor = {}
            gen = self.round_gen
            for offset in sorted(successor):
                kind = self.by_offset[offset]
                self._ensure_event(kind, now, gen)
            return
        # The round is closed: later work at this time starts a fresh round.
        self.round_gen += 1
        self.ran_this_round = set()
        self._round_frontier = -1
        self.round_end_scheduled.pop(now, None)  # bookkeeping must not grow with time
        if self.on_settled is not None:
            self.on_settled(now)

    def retry(self) -> None:
        now = self.env.now
        for kind in self.kinds:
            if kind.parked is not None:
                parked, kind.parked = kind.parked, {}
                for entity in sorted(parked, key=repr):
                    # Normal scheduling enforces the visited-band frontier:
                    # an AGENT retry cannot republish in the current round.
                    self.schedule_entity(kind, entity, now, now)
                continue
            if kind.retryable:
                for _t, entities in kind.retryable.items():
                    for e, ticket in entities.items():
                        pending = kind.pending.get(e)
                        # Newer requests (even completed/cancelled ones) win.
                        if pending is not None and pending[1] == ticket:
                            if pending[0] < now:
                                kind._enqueue(e, now)
                kind.retryable = {}
                if (
                    kind.offset == derive.AGENT
                    and kind.after_run is not None
                    and self.round_open(now)
                    and kind.offset in self.ran_this_round
                ):
                    # Partial publication consumed this round's AGENT slot.
                    # Retry only after ROUND_END, preserving one delta per band.
                    self.successor.setdefault(kind.offset, set()).update(
                        entity
                        for entity, (deadline, _) in kind.pending.items()
                        if deadline <= now
                    )
                else:
                    self._ensure_event(kind, now, self._generation_for(now))


# ---------------------------------------------------------------------------
# Kind construction for a network
# ---------------------------------------------------------------------------


def _ethernets_of(state: NetworkState, device: str) -> set[tuple[str, str]]:
    dev = state.devices.get(device)
    if dev is None:
        return set()
    return {
        (device, n)
        for n, node in dev.interfaces.items()
        if isinstance(node, EthernetNode)
    }


def _bundles_of(state: NetworkState, device: str) -> set[tuple[str, str]]:
    dev = state.devices.get(device)
    if dev is None:
        return set()
    out = {
        (device, n)
        for n, node in dev.interfaces.items()
        if isinstance(node, PortChannelNode)
    }
    for _d, n in list(out):
        for m in derive.bundle_members(dev, n):
            pk = derive.peer_bundle_key(state, device, m.name)
            if pk is not None:
                out.add(pk)
    return out


def _link_endpoints(delta: StateDelta, state: NetworkState) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for lid in delta.links().keys:
        link = state.links.get(lid) or delta.old.links.get(lid)
        if link is not None:
            out.add(link.a)
            out.add(link.b)
    return out


def _interface(state: NetworkState, key: tuple[str, str]):
    dev = state.devices.get(key[0])
    return dev.interfaces.get(key[1]) if dev is not None else None


def carrier_affected(delta: StateDelta, state: NetworkState) -> set[Any]:
    out: set[tuple[str, str]] = set(_link_endpoints(delta, state))
    d = delta.devices()
    for name in d.added + d.changed:
        if delta.config_changed(name):
            for e in _ethernets_of(state, name):
                out.add(e)
                peer = derive.peer_endpoint(state, e[0], e[1])
                if peer is not None:
                    out.add(peer)
        for iface, cfg_changed, _ in delta.interface_changes(name):
            if cfg_changed:
                out.add((name, iface))
                for root in (delta.old, state):
                    if isinstance(_interface(root, (name, iface)), EthernetNode):
                        peer = derive.peer_endpoint(root, name, iface)
                        if peer is not None:
                            out.add(peer)
    # Direct lookup keeps a device-wide change linear; rebuilding its Ethernet
    # set for each endpoint here would enumerate every interface N times.
    return {e for e in out if isinstance(_interface(state, e), EthernetNode)}


def _bundle_of(state: NetworkState, key: tuple[str, str]) -> tuple[str, str] | None:
    node = _interface(state, key)
    if isinstance(node, PortChannelNode):
        return key
    if isinstance(node, EthernetNode) and node.config.aggregate_id is not None:
        return key[0], node.config.aggregate_id
    return None


def lag_affected(delta: StateDelta, state: NetworkState) -> set[Any]:
    out: set[tuple[str, str]] = set()
    d = delta.devices()
    for name in d.added + d.changed:
        if delta.config_changed(name):
            out |= _bundles_of(state, name)
        for iface, cfg, oper in delta.interface_changes(name):
            if cfg or (
                oper and isinstance(_interface(state, (name, iface)), EthernetNode)
            ):
                for root in (delta.old, state):
                    bundle = _bundle_of(root, (name, iface))
                    if bundle is not None:
                        out.add(bundle)
                        node = _interface(root, (name, iface))
                        if isinstance(node, EthernetNode):
                            peer = derive.peer_bundle_key(root, name, iface)
                            if peer is not None:
                                out.add(peer)
    for endpoint in _link_endpoints(delta, state):
        for root in (delta.old, state):
            bundle = _bundle_of(root, endpoint)
            if bundle is not None:
                out.add(bundle)
    return out


def _l3_related(state: NetworkState, key: tuple[str, str]) -> set[tuple[str, str]]:
    """Local/peer L3 owners, including bundle owners for member config changes."""
    out = {key}
    node = _interface(state, key)
    if isinstance(node, EthernetNode):
        owner = _bundle_of(state, key)
        if owner is not None:
            out.add(owner)
        peer = derive.peer_endpoint(state, *key)
        if peer is not None:
            out.add(peer)
            owner = _bundle_of(state, peer)
            if owner is not None:
                out.add(owner)
    elif isinstance(node, PortChannelNode):
        for member in derive.bundle_members(state.devices[key[0]], key[1]):
            peer = derive.peer_endpoint(state, key[0], member.name)
            if peer is not None:
                out.add(_bundle_of(state, peer) or peer)
    return out


def l3_affected(delta: StateDelta, state: NetworkState) -> set[Any]:
    # Per-interface entities coalesce independently; l3_run unions them per
    # device. Plain device names are the full-recompute causes.
    out: set[Any] = set()
    d = delta.devices()
    for name in d.added + d.changed:
        if (
            delta.config_changed(name)
            or delta.device_field_changed(name, 'srv6_sids')
            or (
                name in delta.old.devices
                and not delta.old.devices[name].oper.failure_reported
                and state.devices[name].oper.failure_reported
            )
        ):
            out.add(name)
        for iface, cfg, oper in delta.interface_changes(name):
            if cfg:
                out |= _l3_related(delta.old, (name, iface))
                out |= _l3_related(state, (name, iface))
            elif oper:
                out.add((name, iface))
    for endpoint in _link_endpoints(delta, state):
        out |= _l3_related(delta.old, endpoint)
        out |= _l3_related(state, endpoint)
    return {
        e
        for e in out
        if (e if isinstance(e, str) else e[0]) in state.devices
        and (isinstance(e, str) or e[0] not in out)
    }


def _igp_changed(delta: StateDelta) -> bool:
    d = delta.devices()
    links = delta.links()
    if any(
        any(
            getattr(delta.old.links[lid].config, field)
            != getattr(delta.new.links[lid].config, field)
            for field in ('excluded', 'drain_metrics', 'last_resort')
        )
        for lid in links.changed
    ):
        return True
    affected = set(d.added + d.removed)
    for lid in links.added + links.removed:
        link = delta.new.links.get(lid) or delta.old.links[lid]
        affected.update((link.a[0], link.b[0]))
    for name in d.changed:
        old, new = delta.old.devices[name], delta.new.devices[name]
        if any(
            getattr(old.config, field) != getattr(new.config, field)
            for field in ('excluded', 'drain_metric', 'last_resort')
        ):
            return True
        if delta.device_field_changed(name, 'srv6_sids'):
            affected.add(name)
        for iface, config_changed, oper_changed in delta.interface_changes(name):
            previous, node = old.interfaces.get(iface), new.interfaces.get(iface)
            changed_config = config_changed and _route_config_changed(previous, node)
            changed_oper = (
                oper_changed
                and new.config.enabled
                and (
                    isinstance(node, EthernetNode)
                    and isinstance(previous, EthernetNode)
                    and node.config.aggregate_id is None
                    and node.oper.carrier_effective != previous.oper.carrier_effective
                    or isinstance(node, PortChannelNode)
                    and isinstance(previous, PortChannelNode)
                    and node.oper.oper != previous.oper.oper
                )
            )
            if changed_config or changed_oper:
                for root in (delta.old, delta.new):
                    affected.update(dev for dev, _ in _l3_related(root, (name, iface)))
    if any(learned_changed(delta.old, delta.new, name) for name in sorted(affected)):
        return True
    # Ownership is a routing fact even when an address edit leaves its
    # advertised subnet unchanged (for example, sharing a host address).
    return bool(affected and delta.new.routing_domains) and (
        endpoint_eligibility(delta.old) != endpoint_eligibility(delta.new)
    )


def _route_config_changed(old: Any, new: Any) -> bool:
    if old is None or new is None:
        return True
    if type(old) is not type(new) or old.generation != new.generation:
        return True
    fields = ('admin', 'ipv4', 'ipv6')
    if not isinstance(new, LoopbackNode):
        fields += ('metric', 'unnumbered', 'forwarding_v4', 'forwarding_v6')
    if isinstance(new, EthernetNode):
        fields += ('aggregate_id', 'igp')
    if isinstance(new, PortChannelNode):
        fields += ('min_links',)
    return any(getattr(old.config, f) != getattr(new.config, f) for f in fields)


def fib_affected(delta: StateDelta, _state: NetworkState) -> set[str]:
    # One device deadline installs both families.
    d = delta.devices()
    return {
        name
        for name in d.added + d.changed
        if delta.device_field_changed(name, 'resolver_input_epoch')
    }


def _port_change_waits_for_table(
    old: DeviceState | None, new: DeviceState, state: NetworkState
) -> bool:
    if not (
        old is not None
        and old.l3_interfaces is not new.l3_interfaces
        and old.ribs is new.ribs
        and old.scoped_routes is new.scoped_routes
        and old.ready_eligibility is new.ready_eligibility
        and old.srv6_sids == new.srv6_sids
        and old.srv6_policies is new.srv6_policies
        and old.load_balancers == new.load_balancers
        and not derive.resolver_config_changed(old.config, new.config)
    ):
        return False
    ports = set(diff_pmap(old.l3_interfaces, new.l3_interfaces).keys)
    agent_clients = {agent.client for agent in new.agents.values()}
    other_rows = (
        row
        for rib in new.ribs.values()
        for client, rows in rib.clients.items()
        if client not in agent_clients
        for row in rows.values()
    )
    ctx = derive.DeviceContext(state, new.name, programming=True)
    return not routes_use_ports(
        other_rows, ctx, new.config.resolution_policy or ResolutionPolicy(), ports
    )


def placement_affected(delta: StateDelta, state: NetworkState) -> set[Any]:
    if not state.demands:
        # The last demand went away: one more run empties the report.
        return {'*'} if delta.demands().keys and state.placement is not None else set()
    if delta.links().keys or delta.demands().keys or delta.traffic_classes().keys:
        return {'*'}
    d = delta.devices()
    for name in d.added + d.removed + d.changed:
        if (
            delta.config_changed(name)
            or delta.interface_changes(name)
            or delta.fibs(name).keys
            or delta.device_field_changed(name, 'scoped_fibs')
            or delta.device_field_changed(name, 'installed_eligibility')
            or delta.load_balancers_changed(name)
            or delta.device_field_changed(name, 'srv6_sids')
            or delta.device_field_changed(name, 'srv6_policies')
        ):
            return {'*'}
    return set()


def build_kinds(
    network: Any,
    pipeline_ref: dict[str, Any],
    *,
    settle_delay: core.SimTime = 0.0,
    extra: Iterable[Kind] = (),
) -> list[Kind]:
    """Kinds bound to *network*; ``pipeline_ref['pipeline']`` is filled after
    construction. ``extra`` adds runtime-owned kinds (AGENT, TRANSPORT)."""

    def spf_delay(state: NetworkState, name: str) -> core.SimTime:
        if name == '*' or oracle_igp not in network.sources:
            return 0
        dev = state.devices[name]
        if not dev.config.enabled:
            return 0
        delays = state.domain_spf_delays
        return (
            delays.get(name, dev.config.spf_delay)
            if delays is not None
            else dev.config.spf_delay
        )

    def routes_active(state: NetworkState, name: str) -> bool:
        dev = state.devices.get(name)
        return dev is not None and (dev.config.enabled or dev.oper.failure_reported)

    def needs_install(state: NetworkState, name: str) -> bool:
        dev = state.devices[name]
        return any(
            (outcome := dev.resolver_outcomes.get(af)) is None
            or outcome.processed_epoch != epoch
            for af, epoch in dev.resolver_input_epoch.items()
        )

    # Agent runs that were due when a ready port change started the wait.
    fib_waiting: dict[str, set[str]] = {}

    def due_agents(dev: DeviceState) -> set[str]:
        agents = pipeline_ref['pipeline'].by_offset.get(derive.AGENT)
        if agents is None:
            return set()
        return {name for name in dev.agents if (dev.name, name) in agents.pending}

    def fib_inputs(delta: StateDelta, state: NetworkState) -> set[Any]:
        devices = delta.devices()
        targets = {
            name for name in fib_affected(delta, state) if routes_active(state, name)
        }
        fib = pipeline_ref['pipeline'].by_offset[derive.FIB]
        for name in devices.removed:
            fib_waiting.pop(name, None)
        for name in targets.copy():
            dev = state.devices[name]
            if (
                dev.config.enabled
                and name not in fib.pending
                and (due := due_agents(dev))
                and _port_change_waits_for_table(
                    delta.old.devices.get(name), dev, state
                )
            ):
                fib_waiting.setdefault(name, set()).update(due)
                targets.remove(name)
        # AGENT claims due work before committing its receipt and cancels
        # removed agents before FIB sees the delta.
        for name in fib_waiting.keys() & set(devices.changed):
            dev = state.devices[name]
            waiting = fib_waiting[name]
            if not dev.config.enabled:
                # A suspended calculation does not make the port change ready.
                waiting.difference_update(delta.agents(name).removed)
            elif not delta.old.devices[name].config.enabled:
                # AGENT has already scheduled the callbacks woken by restart.
                waiting.intersection_update(due_agents(dev))
            else:
                waiting.difference_update(
                    key
                    for key in delta.agents(name).keys
                    if key not in dev.agents or not dev.agents[key].table_pending
                )
            if not waiting:
                del fib_waiting[name]
                if routes_active(state, name) and needs_install(state, name):
                    targets.add(name)
        for name in targets:
            fib_waiting.pop(name, None)
        return targets

    def igp_affected(delta: StateDelta, state: NetworkState) -> set[Any]:
        targets = set()
        changed = delta.devices().changed
        restarted = {
            name
            for name in changed
            if state.devices[name].config.enabled
            and not delta.old.devices[name].config.enabled
        }
        if oracle_igp in network.sources:
            if _igp_changed(delta):
                targets.update(
                    name for name in state.devices if routes_active(state, name)
                )
            else:
                # Restarting a device without a new link report is local.
                targets.update(restarted)
                targets.update(
                    name
                    for name in changed
                    if (
                        state.devices[name].oper.failure_reported
                        and not delta.old.devices[name].oper.failure_reported
                    )
                )
        else:
            targets.update(name for name in restarted if needs_install(state, name))
        if any(source is not oracle_igp for source in network.sources):
            # Custom sources retain their whole-network callback and inputs.
            d = delta.devices()
            if delta.links().keys or any(
                delta.config_changed(name)
                or delta.interface_changes(name)
                or delta.device_field_changed(name, 'srv6_sids')
                for name in d.added + d.removed + d.changed
            ):
                targets.add('*')
        return targets

    deferred_l3: set[str] = set()

    # All Ethernet ports are sampled in the first carrier batch on boot.
    # Preserve pending detection across a pause that nobody reported.
    restarting: set[str] = set()

    def carrier_inputs(delta: StateDelta, state: NetworkState) -> set[Any]:
        devices = delta.devices()
        restarting.difference_update(devices.removed)
        for name in devices.changed:
            old = delta.old.devices[name]
            if old.oper.failure_reported and state.devices[name].config.enabled:
                restarting.add(name)
        return carrier_affected(delta, state)

    def carrier_complete(now: core.SimTime, entities: list[Any]) -> None:
        restarting.difference_update(device for device, _ in entities)

    def carrier_run(
        state: NetworkState, now: core.SimTime, entities: list[Any]
    ) -> NetworkState:
        pipeline: Pipeline = pipeline_ref['pipeline']
        kind = pipeline.by_offset[derive.CARRIER]

        def effective(device: str, iface: str, raw: bool) -> bool | None:
            dev = state.devices[device]
            node = dev.interfaces[iface]
            oper = node.oper
            if not dev.config.enabled:
                # IGP reads both ends. Only the live peer can report a loss.
                return oper.carrier_effective
            if device in restarting and not raw:
                return False
            if raw == oper.carrier_effective:
                return raw
            delay = (
                node.config.carrier_delay_up if raw else node.config.carrier_delay_down
            )
            raw_since = (
                max(dev.config.enabled_since, oper.carrier_raw_since)
                if raw == oper.carrier_raw
                else now
            )
            target = max(now, raw_since + delay)
            if now >= target:
                return raw
            pipeline.schedule_entity(kind, (device, iface), target, now)
            return oper.carrier_effective

        return derive.derive_carrier(state, now, entities, effective)

    def lag_run(
        state: NetworkState, now: core.SimTime, entities: list[Any]
    ) -> NetworkState:
        pipeline: Pipeline = pipeline_ref['pipeline']
        kind = pipeline.by_offset[derive.LAG]

        def delay_elapsed(
            key: tuple[str, str], member: str, since: core.SimTime
        ) -> bool:
            cfg = state.devices[key[0]].interfaces[key[1]].config
            target = since + cfg.member_delay_up
            if now >= target:
                return True
            pipeline.schedule_entity(kind, key, target, now)
            return False

        return derive.derive_lag(state, now, entities, delay_elapsed)

    def l3_run(
        state: NetworkState, now: core.SimTime, entities: list[Any]
    ) -> NetworkState:
        pending = pipeline_ref['pipeline'].by_offset[derive.IGP].pending
        ready = []
        for e in entities:
            name = e if isinstance(e, str) else e[0]
            if not routes_active(state, name):
                continue
            timer = pending.get(name)
            if timer is not None and (timer[0] > now or spf_delay(state, name)):
                # A direct external peer is independent of the pending SPF.
                # Refresh this port alone so an open FIB window sees its loss
                # without also exposing internal ports ahead of their table.
                port = (
                    None
                    if isinstance(e, str)
                    else state.devices[name].interfaces.get(e[1])
                )
                if not isinstance(port, EthernetNode) or port.config.igp:
                    deferred_l3.add(name)
                    continue
            ready.append(e if isinstance(e, str) else (name, frozenset((e[1],))))
        return derive.derive_l3(state, now, ready)

    def igp_run(
        state: NetworkState, now: core.SimTime, entities: list[Any]
    ) -> NetworkState:
        targets = {name for name in entities if routes_active(state, name)}
        # Connected rows and interface eligibility are part of the same
        # ready table. A pending FIB must not see an internal port change early.
        delayed = targets & deferred_l3
        if delayed:
            state = derive.derive_l3(state, now, delayed)
        for source in network.sources:
            if source is oracle_igp:
                if targets:
                    state = oracle_igp(state, now, targets, learned=True)
            elif '*' in entities:
                state = source(state, now)
        return state

    def igp_complete(now: core.SimTime, entities: list[Any]) -> None:
        deferred_l3.difference_update(entities)
        # A FIB deadline that expired during an unreported outage did not
        # program anything. The ready table may be unchanged after restart.
        pipeline: Pipeline = pipeline_ref['pipeline']
        state = network.state
        fib = pipeline.by_offset[derive.FIB]
        resume = {
            name
            for name in entities
            if name != '*'
            and name not in fib.pending
            and name not in fib_waiting
            and routes_active(state, name)
            and needs_install(state, name)
        }
        pipeline.mark(fib, resume, now, state)

    def fib_run(
        state: NetworkState, now: core.SimTime, entities: list[Any]
    ) -> NetworkState:
        return derive.derive_fib(
            state,
            (
                (name, af)
                for name in entities
                if routes_active(state, name)
                for af in derive.AFS
            ),
        )

    def placement_run(
        state: NetworkState, now: core.SimTime, entities: list[Any]
    ) -> NetworkState:
        return network._placement(state)

    def fib_update_time(state: NetworkState, entity: Any) -> core.SimTime:
        dev = state.devices.get(entity)
        return dev.config.fib_update_time if dev is not None else 0.0

    return [
        Kind(
            derive.CARRIER,
            DEBOUNCE,
            carrier_run,
            carrier_inputs,
            after_run=carrier_complete,
        ),
        Kind(derive.LAG, COALESCE, lag_run, lag_affected),
        Kind(derive.L3, COALESCE, l3_run, l3_affected),
        Kind(
            derive.IGP,
            COALESCE,
            igp_run,
            igp_affected,
            spf_delay,
            keep_deadline=True,
            after_run=igp_complete,
        ),
        Kind(
            derive.FIB,
            COALESCE,
            fib_run,
            fib_inputs,
            fib_update_time,
            keep_deadline=True,
        ),
        Kind(
            derive.PLACEMENT,
            COALESCE,
            placement_run,
            placement_affected,
            lambda s, e: settle_delay,
        ),
        *extra,
    ]


def dirty_everything(
    pipeline: Pipeline, state: NetworkState, now: core.SimTime
) -> None:
    for kind in pipeline.kinds:
        if kind.offset == derive.CARRIER:
            entities = {e for d in state.devices for e in _ethernets_of(state, d)}
        elif kind.offset == derive.LAG:
            entities = {b for d in state.devices for b in _bundles_of(state, d)}
        elif kind.offset == derive.L3:
            entities = set(state.devices)
        elif kind.offset == derive.FIB:
            entities = set(state.devices)
        elif kind.offset == derive.IGP:
            sources = pipeline.network.sources
            entities = set(state.devices) if oracle_igp in sources else set()
            if any(source is not oracle_igp for source in sources):
                entities.add('*')
        elif kind.offset == derive.AGENT:
            continue  # agents are not derivations of the tree: nothing to redo
        else:
            entities = {'*'}
        pipeline.mark(kind, entities, now, state)


__all__ = [
    'Pipeline',
    'Kind',
    'StageEvent',
    'ConvergenceError',
    'build_kinds',
    'dirty_everything',
    'ROUND_END',
    'COALESCE',
    'DEBOUNCE',
    'dataclasses',
]
