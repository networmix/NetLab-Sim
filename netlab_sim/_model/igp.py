"""Oracle IGP: a ``RouteSource`` that installs shortest-path ECMP routes.

Per device and address family: Dijkstra over interfaces that are L3
usable for that family, with interface metrics as costs, destinations =
every device's loopback and interface prefixes. Next-hops are interface +
neighbor address on numbered links and interface-only on unnumbered
links (RFC 8950 style). Rows carry the ``igp`` client at distance 110 and
are installed with ``sync`` so unchanged rows keep their identity.
"""

from __future__ import annotations

import dataclasses
import heapq
from collections.abc import Collection

from netlab_sim._base.core import SimTime
from netlab_sim._model import derive
from netlab_sim._model.addressing import AddressFamily, mask_for
from netlab_sim._model.contracts import IGP, IGP_PROFILE
from netlab_sim._model.domains import Scope, endpoint_eligibility
from netlab_sim._model.interfaces import (
    AdminState,
    EthernetNode,
    InterfaceNode,
    LoopbackNode,
    PortChannelNode,
    forwarding_enabled,
    l3_usable,
)
from netlab_sim._model.routing import Nexthop, RibState, Route, rib_apply
from netlab_sim._model.state import NetworkState, PMap, canon


def _known_usable(
    state: NetworkState, device: str, node: InterfaceNode, af: int, learned: bool
) -> bool:
    if isinstance(node, EthernetNode) and not node.config.igp:
        return False
    if not learned:
        return l3_usable(node, af)
    if node.config.admin != AdminState.UP:
        return False
    if isinstance(node, LoopbackNode):
        return True  # remote routers retain the advertisement while reachable
    if not forwarding_enabled(node.config, af):
        return False
    if isinstance(node, EthernetNode):
        return node.config.aggregate_id is None and (
            node.oper.carrier_effective
            if state.devices[device].config.enabled
            else derive.unreported_member(state, device, node)
        )
    return sum(m.active for m in node.oper.members.values()) >= node.config.min_links


def _egresses(
    state: NetworkState, device: str, af: int, *, learned: bool = False
) -> list[tuple[str, str, int, int | None, int | None, int, bool]]:
    """Usable egresses, with effective metric and last-resort mark."""
    dev = state.devices[device]
    out = []
    for name, node in dev.interfaces.sorted_items():
        if isinstance(node, LoopbackNode) or not _known_usable(
            state, device, node, af, learned
        ):
            continue
        member = name
        if isinstance(node, EthernetNode):
            peer = derive.peer_endpoint(state, device, name)
            if peer is None:
                continue
            peer_dev = peer[0]
            peer_node = derive.l3_owner(state, peer[0], peer[1])
        else:
            peer_dev = None
            peer_node = None
            for m in derive.bundle_members(dev, name):
                pk = derive.peer_bundle_key(state, device, m.name)
                if pk is not None:
                    member = m.name
                    peer_dev = pk[0]
                    peer_node = state.devices[pk[0]].interfaces.get(pk[1])
                    break
            if peer_dev is None:
                continue
        if (
            peer_node is None
            or not _known_usable(state, peer_dev, peer_node, af, learned)
            or derive.excluded_egress(state, device, name)
        ):
            continue
        peer_addr = None
        bits = 32 if af == AddressFamily.IPV4 else 128
        local_addrs = node.config.ipv4 if af == AddressFamily.IPV4 else node.config.ipv6
        peer_addrs = (
            peer_node.config.ipv4 if af == AddressFamily.IPV4 else peer_node.config.ipv6
        )
        for host, plen in local_addrs:
            mask = mask_for(plen, bits)
            for phost, _ in peer_addrs:
                if (phost & mask) == (host & mask):
                    peer_addr = phost
                    break
            if peer_addr is not None:
                break
        wire = derive.link_of(state, device, member)
        increment = dev.config.drain_metric
        marked = dev.config.last_resort
        if wire is not None:
            direction = wire.direction((device, member))
            increment = max(increment, wire.config.drain_metrics[direction])
            marked |= bool(wire.config.last_resort & (1 << direction))
        out.append(
            (
                name,
                peer_dev,
                node.config.metric + increment,
                peer_addr,
                af if peer_addr is not None else None,
                node.config.igp_weight if isinstance(node, EthernetNode) else 1,
                marked,
            )
        )
    return out


def _destinations(
    state: NetworkState, device: str, af: int, *, learned: bool = False
) -> list[tuple[tuple[int, int], int]]:
    """Prefixes a device originates: loopbacks and interface subnets."""
    dev = state.devices[device]
    if dev.config.excluded:
        return []
    bits = 32 if af == AddressFamily.IPV4 else 128
    out: dict[tuple[int, int], int] = {}
    for node in dev.interfaces.values():
        if isinstance(node, EthernetNode) and node.config.aggregate_id is not None:
            continue
        if not _known_usable(state, device, node, af, learned):
            continue
        metric = dev.config.drain_metric if isinstance(node, LoopbackNode) else 0
        for host, plen in (
            node.config.ipv4 if af == AddressFamily.IPV4 else node.config.ipv6
        ):
            prefix = host & mask_for(plen, bits), plen
            out[prefix] = min(metric, out.get(prefix, metric))
    if (
        af == AddressFamily.IPV6
        and (learned or dev.config.enabled)
        and dev.srv6_sids is not None
    ):
        out.update((loc.prefix, 0) for loc in dev.srv6_sids.locators.values())
    return sorted(out.items())


def learned_links(state: NetworkState) -> tuple[tuple[str, str, int], ...]:
    """Every direction the IGP has learned: the router, its interface, the metric.

    This is what a controller that listens to the IGP knows of the topology.
    """
    return tuple(
        (name, egress[0], egress[2])
        for name in sorted(state.devices)
        for egress in _egresses(state, name, AddressFamily.IPV4, learned=True)
    )


def learned_changed(old: NetworkState, new: NetworkState, device: str) -> bool:
    """Compare the same adjacencies, metrics and prefixes that SPF reads."""
    if device not in old.devices or device not in new.devices:
        present = old if device in old.devices else new
        return any(
            _egresses(present, device, af, learned=True)
            or _destinations(present, device, af, learned=True)
            for af in (AddressFamily.IPV4, AddressFamily.IPV6)
        )
    for af in (AddressFamily.IPV4, AddressFamily.IPV6):
        if _egresses(old, device, af, learned=True) != _egresses(
            new, device, af, learned=True
        ) or _destinations(old, device, af, learned=True) != _destinations(
            new, device, af, learned=True
        ):
            return True
    return False


@dataclasses.dataclass(frozen=True, slots=True)
class _Topology:
    """One family's invocation-local SPF inputs, indexed in device-name order."""

    names: tuple[str, ...]
    graph: tuple[
        tuple[tuple[str, int, int, int | None, int | None, int, bool], ...], ...
    ]
    destinations: tuple[tuple[tuple[tuple[int, int], int], ...], ...]
    marked: bool = False


def _topology(
    state: NetworkState, names: tuple[str, ...], af: int, *, learned: bool = False
) -> _Topology:
    destinations = tuple(
        tuple(_destinations(state, name, af, learned=learned)) for name in names
    )
    # Only a globally empty catalogue permits skipping SPF. Addressless devices
    # can still forward unnumbered traffic for destinations on other devices.
    if not any(destinations):
        return _Topology(names, (), destinations)
    indices = {name: i for i, name in enumerate(names)}
    graph = tuple(
        tuple(
            (iface, indices[peer], metric, addr, paf, weight, marked)
            for iface, peer, metric, addr, paf, weight, marked in _egresses(
                state, name, af, learned=learned
            )
        )
        if learned or state.devices[name].config.enabled
        else ()
        for name in names
    )
    return _Topology(
        names, graph, destinations, any(e[-1] for edges in graph for e in edges)
    )


def _paths(topology: _Topology, source: int, *, clean: bool = False):
    # Integer indices avoid per-source string-keyed dictionaries. Name order
    # preserves the old heap tie-break and route ordering exactly.
    dist = [-1] * len(topology.names)
    dist[source] = 0
    first_hops: list[set[tuple[str, int | None, int | None, int]]] = [
        set() for _ in topology.names
    ]
    heap = [(0, source)]
    done = [False] * len(topology.names)
    while heap:
        d, u = heapq.heappop(heap)
        if done[u]:
            continue
        done[u] = True
        for iface, v, metric, peer_addr, peer_af, weight, marked in topology.graph[u]:
            if clean and marked:
                continue
            nd = d + metric
            hops = (
                {(iface, peer_addr, peer_af, weight)} if u == source else first_hops[u]
            )
            if dist[v] < 0 or nd < dist[v]:
                dist[v] = nd
                first_hops[v] = set(hops)
                heapq.heappush(heap, (nd, v))
            elif nd == dist[v]:
                first_hops[v] |= hops
    return dist, first_hops


def _scoped_topologies(
    scopes: list[Scope],
    names: tuple[str, ...],
    topologies: tuple[tuple[int, _Topology], ...],
) -> dict[Scope, tuple[tuple[int, _Topology], ...]]:
    """Use the same learned links and prefix catalogue for every eligibility mask."""
    if not scopes:
        return {}
    indices = {name: i for i, name in enumerate(names)}
    result: dict[Scope, tuple[tuple[int, _Topology], ...]] = {}
    for scope in scopes:
        barred = {indices[name] for name in scope if name in indices}
        families = []
        for af, topology in topologies:
            graph = tuple(
                () if i in barred else tuple(e for e in edges if e[1] not in barred)
                for i, edges in enumerate(topology.graph)
            )
            families.append(
                (
                    af,
                    _Topology(
                        names,
                        graph,
                        tuple(
                            () if i in barred else rows
                            for i, rows in enumerate(topology.destinations)
                        ),
                        any(e[-1] for edges in graph for e in edges),
                    ),
                )
            )
        result[scope] = tuple(families)
    return result


def _routes(topology: _Topology, source: int, af: int) -> tuple[Route, ...]:
    if not topology.graph:
        return ()
    dist, first_hops = _paths(topology, source)
    clean_dist, clean_hops = (
        _paths(topology, source, clean=True) if topology.marked else (dist, first_hops)
    )
    rows: list[Route] = []
    local = {prefix for prefix, _ in topology.destinations[source]}
    clean_prefixes = (
        {
            prefix
            for target, origins in enumerate(topology.destinations)
            if clean_dist[target] >= 0
            for prefix, _ in origins
        }
        if topology.marked
        else set()
    )
    for target, name in enumerate(topology.names):
        if target == source:
            continue
        for prefix, prefix_metric in topology.destinations[target]:
            if prefix in local:
                continue
            # A router picks from its own position. A downstream router can
            # prefer a clear continuation even when the source has none.
            use_clean = prefix in clean_prefixes
            hops = clean_hops[target] if use_clean else first_hops[target]
            if not hops:
                continue
            nexthops = tuple(
                Nexthop.via(iface, addr, paf, weight=weight)
                for iface, addr, paf, weight in sorted(
                    hops, key=lambda h: (h[0], h[1] or -1)
                )
            )
            rows.append(
                Route(
                    prefix,
                    af,
                    IGP,
                    IGP_PROFILE.distance,
                    nexthops,
                    metric=(clean_dist[target] if use_clean else dist[target])
                    + prefix_metric,
                    distinguisher=(name,),
                )
            )
    # Several targets may originate the same prefix (anycast): keep distinct rows by distinguisher.
    return tuple(rows)


def shortest_path_routes(
    state: NetworkState, device: str, af: int
) -> tuple[Route, ...]:
    """ECMP shortest-path rows from *device* to every originated prefix."""
    if not state.devices[device].config.enabled:
        return ()
    names = tuple(sorted(state.devices))
    return _routes(_topology(state, names, af), names.index(device), af)


def oracle_igp(
    state: NetworkState,
    now: SimTime,
    targets: Collection[str] | None = None,
    *,
    learned: bool = False,
) -> NetworkState:
    """Sync ``igp`` rows, reusing SPF inputs only within this invocation."""
    names = tuple(sorted(state.devices))
    topologies = tuple(
        (af, _topology(state, names, af, learned=learned))
        for af in (AddressFamily.IPV4, AddressFamily.IPV6)
    )
    eligibility = endpoint_eligibility(state) if state.routing_domains else None
    scopes = (
        _scoped_topologies(eligibility.scopes(names), names, topologies)
        if eligibility is not None
        else {}
    )
    devices = state.devices.builder()
    for source, name in enumerate(names):
        if targets is not None and name not in targets:
            continue
        dev = state.devices[name]
        ribs = dev.ribs.builder()
        for af, topology in topologies:
            rib = dev.ribs.get(af) or RibState.empty(af)
            rows = _routes(topology, source, af) if dev.config.enabled else ()
            # Empty families must still sync, withdrawing their stale IGP rows.
            new_rib = rib_apply(rib, sync=(IGP, rows))
            if new_rib is not rib:
                ribs.set(af, new_rib)
        built = ribs.build()
        scoped = dev.scoped_routes
        if scopes:
            scoped = canon(
                scoped,
                PMap(
                    (
                        (mask, af),
                        _routes(topology, source, af) if dev.config.enabled else (),
                    )
                    for mask, families in scopes.items()
                    for af, topology in families
                ),
            )
        elif scoped is not None:
            scoped = None
        ready = canon(dev.ready_eligibility, eligibility)
        if (
            built is not dev.ribs
            or scoped is not dev.scoped_routes
            or ready is not dev.ready_eligibility
        ):
            devices.set(
                name,
                dataclasses.replace(
                    dev, ribs=built, scoped_routes=scoped, ready_eligibility=ready
                ),
            )
    new_devices = devices.build()
    return (
        state
        if new_devices is state.devices
        else dataclasses.replace(state, devices=new_devices)
    )


__all__ = [
    'learned_links',
    'oracle_igp',
    'shortest_path_routes',
    'PMap',
    'PortChannelNode',
]
