"""The kinds that derive a network, and what each commit makes them redo."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from netlab_sim._base import core
from netlab_sim._base.rounds import COALESCE, DEBOUNCE, Kind, Pipeline
from netlab_sim._model import derive
from netlab_sim._model.domains import endpoint_eligibility
from netlab_sim._model.flows import SharingDidNotSettle
from netlab_sim._model.igp import learned_changed, oracle_igp
from netlab_sim._model.interfaces import EthernetNode, LoopbackNode, PortChannelNode
from netlab_sim._model.routing import ResolutionPolicy, routes_use_ports
from netlab_sim._model.state import DeviceState, NetworkState, StateDelta, diff_pmap
from netlab_sim._runtime.steps import Cause, Steps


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
    if delta.links().keys or delta.demands().keys:
        return {'*'}
    d = delta.devices()
    for name in d.added + d.removed + d.changed:
        if (
            delta.config_changed(name)
            or delta.interface_changes(name)
            or delta.fibs(name).keys
            or delta.device_field_changed(name, 'scoped_fibs')
            or delta.device_field_changed(name, 'installed_eligibility')
            or delta.device_field_changed(name, 'srv6_sids')
            or delta.device_field_changed(name, 'srv6_policies')
        ):
            return {'*'}
    return set()


@dataclass(slots=True)
class PendingDerivations:
    """Work deferred across pipeline rounds by the forwarding stages."""

    # Agent runs that were due when a ready port change started the wait.
    fib_waiting: dict[str, set[str]] = field(default_factory=dict)
    deferred_l3: set[str] = field(default_factory=set)
    # The first carrier batch after a boot samples all Ethernet ports.
    restarting: set[str] = field(default_factory=set)
    carrier_origins: dict[tuple[str, str], tuple[core.SimTime, Cause | None]] = field(
        default_factory=dict
    )

    def idle(self) -> bool:
        return not (
            self.fib_waiting
            or self.deferred_l3
            or self.restarting
            or self.carrier_origins
        )


def build_kinds(
    network: Any,
    pipeline_ref: dict[str, Any],
    *,
    extra: Iterable[Kind] = (),
    pending: PendingDerivations | None = None,
) -> list[Kind]:
    """Kinds bound to *network*; ``pipeline_ref['pipeline']`` is filled after
    construction. ``extra`` adds runtime-owned kinds (AGENT, TRANSPORT)."""

    pending = PendingDerivations() if pending is None else pending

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
            pending.fib_waiting.pop(name, None)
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
                pending.fib_waiting.setdefault(name, set()).update(due)
                targets.remove(name)
        # AGENT claims due work before committing its receipt and cancels
        # removed agents before FIB sees the delta.
        for name in pending.fib_waiting.keys() & set(devices.changed):
            dev = state.devices[name]
            waiting = pending.fib_waiting[name]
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
                del pending.fib_waiting[name]
                if routes_active(state, name) and needs_install(state, name):
                    targets.add(name)
        for name in targets:
            pending.fib_waiting.pop(name, None)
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

    def carrier_inputs(delta: StateDelta, state: NetworkState) -> set[Any]:
        devices = delta.devices()
        pending.restarting.difference_update(devices.removed)
        for name in devices.changed:
            old = delta.old.devices[name]
            if old.oper.failure_reported and state.devices[name].config.enabled:
                pending.restarting.add(name)
        affected = carrier_affected(delta, state)
        if pending.carrier_origins and (devices.removed or delta.links().removed):
            for entity in tuple(pending.carrier_origins):
                if not isinstance(_interface(state, entity), EthernetNode):
                    pending.carrier_origins.pop(entity)
        return affected

    def carrier_complete(now: core.SimTime, entities: list[Any]) -> None:
        pending.restarting.difference_update(device for device, _ in entities)

    def carrier_run(
        state: NetworkState, now: core.SimTime, entities: list[Any]
    ) -> NetworkState:
        pipeline: Pipeline = pipeline_ref['pipeline']
        kind = pipeline.by_offset[derive.CARRIER]

        def effective(device: str, iface: str, raw: bool) -> bool | None:
            entity = device, iface
            dev = state.devices[device]
            node = dev.interfaces[iface]
            oper = node.oper
            if not dev.config.enabled:
                # IGP reads both ends. Only the live peer can report a loss.
                return oper.carrier_effective
            if device in pending.restarting and not raw:
                pending.carrier_origins.pop(entity, None)
                return False
            if raw == oper.carrier_effective:
                pending.carrier_origins.pop(entity, None)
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
                pending.carrier_origins.pop(entity, None)
                return raw
            pipeline.schedule_entity(kind, entity, target, now)
            if isinstance(steps := pipeline.watcher, Steps):
                # Resampling a port does not replace the input that armed its
                # debounce timer. Keep the start and its cause together.
                origin = pending.carrier_origins.get(entity)
                if origin is None or origin[0] != raw_since or raw != oper.carrier_raw:
                    origin = (
                        raw_since,
                        steps.carrier_origin(entity) if raw_since == now else None,
                    )
                    pending.carrier_origins[entity] = origin
                steps.remember_wait(kind.offset, entity, origin)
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
        igp_pending = pipeline_ref['pipeline'].by_offset[derive.IGP].pending
        ready = []
        for e in entities:
            name = e if isinstance(e, str) else e[0]
            if not routes_active(state, name):
                continue
            timer = igp_pending.get(name)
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
                    pending.deferred_l3.add(name)
                    continue
            ready.append(e if isinstance(e, str) else (name, frozenset((e[1],))))
        return derive.derive_l3(state, now, ready)

    def igp_run(
        state: NetworkState, now: core.SimTime, entities: list[Any]
    ) -> NetworkState:
        targets = {name for name in entities if routes_active(state, name)}
        # Connected rows and interface eligibility are part of the same
        # ready table. A pending FIB must not see an internal port change early.
        delayed = targets & pending.deferred_l3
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
        pending.deferred_l3.difference_update(entities)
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
            and name not in pending.fib_waiting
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
        try:
            return network._placement(state)
        except SharingDidNotSettle as error:
            error.at = now
            raise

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
            name='carrier',
        ),
        Kind(derive.LAG, COALESCE, lag_run, lag_affected, name='lag'),
        Kind(derive.L3, COALESCE, l3_run, l3_affected, name='l3'),
        Kind(
            derive.IGP,
            COALESCE,
            igp_run,
            igp_affected,
            spf_delay,
            keep_deadline=True,
            after_run=igp_complete,
            name='igp',
        ),
        Kind(
            derive.FIB,
            COALESCE,
            fib_run,
            fib_inputs,
            fib_update_time,
            keep_deadline=True,
            name='fib',
        ),
        Kind(
            derive.PLACEMENT,
            COALESCE,
            placement_run,
            placement_affected,
            name='placement',
        ),
        *extra,
    ]


def dirty_everything(pipeline: Pipeline, network: Any, now: core.SimTime) -> None:
    state: NetworkState = network.state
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
            sources = network.sources
            entities = set(state.devices) if oracle_igp in sources else set()
            if any(source is not oracle_igp for source in sources):
                entities.add('*')
        elif kind.offset == derive.AGENT:
            continue  # agents are not derivations of the tree: nothing to redo
        else:
            entities = {'*'}
        pipeline.mark(kind, entities, now, state)


__all__ = ['build_kinds', 'dirty_everything']
