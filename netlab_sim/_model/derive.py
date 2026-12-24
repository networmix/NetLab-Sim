"""Every derivation of the state tree, and the kind order.

Each derivation is a pure function ``(NetworkState, now, ...) -> NetworkState``
that returns the same root when nothing changed. ``converge`` runs them in
kind order until the tree is stable; the runtime schedules the same
functions per kind with delays.
"""

from __future__ import annotations

import dataclasses
from fractions import Fraction
from typing import Callable, Iterable

from netlab_sim._base.core import SimTime
from netlab_sim._model import srv6
from netlab_sim._model.addressing import AddressFamily, MacAddress
from netlab_sim._model.contracts import (
    CONNECTED,
    CONNECTED_PROFILE,
    LOCAL,
    LOCAL_PROFILE,
    OPEN_R,
    SRV6_LOCAL,
)
from netlab_sim._model.contracts import IGP as IGP_CLIENT
from netlab_sim._model.forwarding import Fib, NeighborTable
from netlab_sim._model.interfaces import (
    AdminState,
    BundleInput,
    EthernetNode,
    LoopbackNode,
    MemberInput,
    OperState,
    PortChannelNode,
    derive_ethernet,
    derive_lag_component,
    derive_loopback,
    forwarding_enabled,
    has_global_address,
    l3_usable,
)
from netlab_sim._model.links import Endpoint, LinkNode
from netlab_sim._model.routing import (
    SRV6_LOCAL_NH,
    UNREACHABLE,
    Nexthop,
    ResolutionPolicy,
    RibState,
    Route,
    resolve_fib,
    rib_apply,
)
from netlab_sim._model.state import (
    DeviceConfig,
    DeviceState,
    NetworkState,
    PMap,
    canon,
    diff_pmap,
    record,
)

# Kind order (priority offsets above core.DEFERRED).
CARRIER = 0
LAG = 1
L3 = 2
IGP = 3
AGENT = 4
FIB = 5
TRANSPORT = 6
PLACEMENT = 7

AFS = (AddressFamily.IPV4, AddressFamily.IPV6)


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------


def peer_endpoint(
    state: NetworkState, device: str, iface: str
) -> tuple[str, str] | None:
    node = state.devices[device].interfaces.get(iface)
    if not isinstance(node, EthernetNode) or node.link is None:
        return None
    link = state.links.get(node.link)
    if link is None:
        return None
    return link.other((device, iface))


def link_of(state: NetworkState, device: str, iface: str) -> LinkNode | None:
    node = state.devices[device].interfaces.get(iface)
    if not isinstance(node, EthernetNode) or node.link is None:
        return None
    return state.links.get(node.link)


@record
class InterfaceIndex:
    interfaces: PMap[str, object]
    bundles: PMap[str, tuple[str, ...]]


def _interface_index(dev: DeviceState) -> InterfaceIndex:
    """Update membership from changed interface shards, without a runtime cache.

    The input map is an identity certificate. Pure callers with an uncommitted
    candidate get a fresh correct index too; committed devices retain it.
    """
    old: InterfaceIndex | None = dev.interface_index
    if old is not None and old.interfaces is dev.interfaces:
        return old
    previous = old.interfaces if old is not None else None
    bundles = old.bundles if old is not None else PMap()
    changed: dict[str, set[str]] = {}
    for name in diff_pmap(previous, dev.interfaces, by_identity=True).keys:
        before = previous.get(name) if previous is not None else None
        after = dev.interfaces.get(name)
        old_po = (
            before.config.aggregate_id if isinstance(before, EthernetNode) else None
        )
        new_po = after.config.aggregate_id if isinstance(after, EthernetNode) else None
        if old_po == new_po:
            continue
        if old_po is not None:
            if old_po not in changed:
                changed[old_po] = set(bundles.get(old_po, ()))
            changed[old_po].discard(name)
        if new_po is not None:
            if new_po not in changed:
                changed[new_po] = set(bundles.get(new_po, ()))
            changed[new_po].add(name)
    builder = bundles.builder()
    for po, names in sorted(changed.items()):
        if names:
            builder.set(po, canon(bundles.get(po), tuple(sorted(names))))
        else:
            builder.remove(po)
    return InterfaceIndex(dev.interfaces, builder.build())


def bundle_members(dev: DeviceState, po: str) -> list[EthernetNode]:
    names = _interface_index(dev).bundles.get(po, ())
    return sorted((dev.interfaces[name] for name in names), key=lambda n: n.index)


def l3_owner(state: NetworkState, device: str, iface: str):
    """The L3 entity for a port: its bundle if it is a member, else itself."""
    node = state.devices[device].interfaces[iface]
    if isinstance(node, EthernetNode) and node.config.aggregate_id is not None:
        return state.devices[device].interfaces.get(node.config.aggregate_id)
    return node


def link_addresses(
    state: NetworkState, endpoint: tuple[str, str], af: int
) -> tuple[tuple[int, int], ...]:
    """Addresses the peer owns on this link, on its bundle if it has one."""
    device, iface = endpoint
    dev = state.devices.get(device)
    if dev is None or iface not in dev.interfaces:
        return ()
    owner = l3_owner(state, device, iface)
    if owner is None:
        return ()
    return owner.config.ipv4 if af == AddressFamily.IPV4 else owner.config.ipv6


def peer_owns_address(
    state: NetworkState, endpoint: tuple[str, str], af: int, address: int
) -> bool:
    return any(host == address for host, _ in link_addresses(state, endpoint, af))


def peer_bundle_key(
    state: NetworkState, device: str, member: str
) -> tuple[str, str] | None:
    peer = peer_endpoint(state, device, member)
    if peer is None:
        return None
    pnode = state.devices[peer[0]].interfaces.get(peer[1])
    if isinstance(pnode, EthernetNode) and pnode.config.aggregate_id is not None:
        return (peer[0], pnode.config.aggregate_id)
    return None


def link_capacity(state: NetworkState, link: LinkNode) -> float | Fraction:
    """The configured override, else the slower end's speed, exactly as written."""
    if link.config.capacity is not None:
        return link.config.capacity
    a = state.devices[link.a[0]].interfaces[link.a[1]]
    b = state.devices[link.b[0]].interfaces[link.b[1]]
    return min(a.config.speed, b.config.speed)


def excluded_wire(state: NetworkState, link: LinkNode, endpoint: Endpoint) -> bool:
    return bool(link.config.excluded & (1 << link.direction(endpoint))) or (
        state.devices[link.other(endpoint)[0]].config.excluded
    )


def excluded_egress(state: NetworkState, device: str, iface: str) -> bool:
    """True when a drain withdraws every wire of the installed egress."""
    dev = state.devices[device]
    if dev.config.excluded:
        return True
    node = dev.interfaces.get(iface)
    if isinstance(node, PortChannelNode):
        members = (name for name, oper in node.oper.members.items() if oper.active)
        wires = [(name, link_of(state, device, name)) for name in members]
        return bool(wires) and all(
            link is not None and excluded_wire(state, link, (device, name))
            for name, link in wires
        )
    link = link_of(state, device, iface)
    return link is not None and excluded_wire(state, link, (device, iface))


# ---------------------------------------------------------------------------
# CARRIER
# ---------------------------------------------------------------------------


def derive_carrier(
    state: NetworkState,
    now: SimTime,
    targets: Iterable[tuple[str, str]] | None = None,
    effective: Callable[[str, str, bool], bool | None] | None = None,
) -> NetworkState:
    """Ethernet oper state. ``effective(device, iface, raw)`` returns the
    debounced carrier or ``None`` to use the raw value (clock-free)."""
    if targets is None:
        targets = [
            (d, n)
            for d, dev in state.devices.sorted_items()
            for n, node in dev.interfaces.sorted_items()
            if isinstance(node, EthernetNode)
        ]
    devices = state.devices.builder()
    for device, iface in targets:
        dev = devices[device]
        node = dev.interfaces.get(iface)
        if not isinstance(node, EthernetNode):
            continue
        link = link_of(state, device, iface)
        peer = link.other((device, iface)) if link is not None else None
        peer_cfg = None
        peer_enabled = False
        if peer is not None:
            pnode = state.devices[peer[0]].interfaces.get(peer[1])
            if isinstance(pnode, EthernetNode):
                peer_cfg = pnode.config
                peer_enabled = state.devices[peer[0]].config.enabled
        raw_now, _ = _raw(link, peer_cfg, peer_enabled)
        eff = effective(device, iface, raw_now) if effective is not None else None
        oper = derive_ethernet(
            node,
            dev.config.enabled,
            link.oper if link else None,
            peer_cfg,
            peer_enabled,
            eff,
            now,
        )
        if oper is not node.oper:
            devices.set(
                device,
                dataclasses.replace(
                    dev,
                    interfaces=dev.interfaces.set(
                        iface, dataclasses.replace(node, oper=oper)
                    ),
                ),
            )
        if (
            effective is not None
            and dev.config.enabled
            and peer is not None
            and oper.carrier_lost_to_peer
            and node.config.admin == AdminState.UP
            and node.oper.carrier_effective
            and not oper.carrier_effective
        ):
            failed = devices[peer[0]]
            if not failed.oper.failure_reported:
                devices.set(
                    peer[0],
                    dataclasses.replace(
                        failed,
                        oper=dataclasses.replace(failed.oper, failure_reported=True),
                    ),
                )
    new_devices = devices.build()
    return (
        state
        if new_devices is state.devices
        else dataclasses.replace(state, devices=new_devices)
    )


def _raw(link, peer_cfg, peer_enabled):
    from netlab_sim._model.interfaces import raw_carrier

    return raw_carrier(link.oper if link else None, peer_cfg, peer_enabled)


# ---------------------------------------------------------------------------
# LAG
# ---------------------------------------------------------------------------


def _components(
    state: NetworkState, keys: Iterable[tuple[str, str]]
) -> list[set[tuple[str, str]]]:
    seen: set[tuple[str, str]] = set()
    comps: list[set[tuple[str, str]]] = []
    for key in keys:
        if key in seen:
            continue
        comp: set[tuple[str, str]] = set()
        stack = [key]
        while stack:
            k = stack.pop()
            if k in comp:
                continue
            comp.add(k)
            dev = state.devices.get(k[0])
            if dev is None or not isinstance(dev.interfaces.get(k[1]), PortChannelNode):
                continue
            for m in bundle_members(dev, k[1]):
                pk = peer_bundle_key(state, k[0], m.name)
                if pk is not None and pk not in comp:
                    stack.append(pk)
        seen |= comp
        comps.append(comp)
    return comps


def unreported_member(state: NetworkState, device: str, member: EthernetNode) -> bool:
    """A port on a failed device whose link is still up to routing."""
    if member.config.admin != AdminState.UP or not member.oper.carrier_effective:
        return False
    peer = peer_endpoint(state, device, member.name)
    if peer is None:
        return False
    node = state.devices[peer[0]].interfaces.get(peer[1])
    return isinstance(node, EthernetNode) and node.oper.carrier_effective


def derive_lag(
    state: NetworkState,
    now: SimTime,
    targets: Iterable[tuple[str, str]] | None = None,
    delay_elapsed: Callable[[tuple[str, str], str, SimTime], bool] | None = None,
) -> NetworkState:
    if targets is None:
        targets = [
            (d, n)
            for d, dev in state.devices.sorted_items()
            for n, node in dev.interfaces.sorted_items()
            if isinstance(node, PortChannelNode)
        ]
    devices = state.devices.builder()
    for comp in _components(state, targets):
        bundles: dict[tuple[str, str], BundleInput] = {}
        for key in sorted(comp):
            dev = state.devices.get(key[0])
            if dev is None:
                continue
            node = dev.interfaces.get(key[1])
            if not isinstance(node, PortChannelNode):
                continue
            members = []
            for m in bundle_members(dev, key[1]):
                link = link_of(state, key[0], m.name)
                members.append(
                    MemberInput(
                        m.name,
                        m.index,
                        m.oper.oper == OperState.UP
                        or (
                            not dev.config.enabled
                            and unreported_member(state, key[0], m)
                        ),
                        peer_bundle_key(state, key[0], m.name),
                        link_capacity(state, link) if link is not None else 0.0,
                    )
                )
            bundles[key] = BundleInput(
                key, node.config, dev.config.enabled, tuple(members), node.oper
            )
        for key, oper in derive_lag_component(bundles, now, delay_elapsed).items():
            dev = devices[key[0]]
            node = dev.interfaces[key[1]]
            if oper is not node.oper:
                devices.set(
                    key[0],
                    dataclasses.replace(
                        dev,
                        interfaces=dev.interfaces.set(
                            key[1], dataclasses.replace(node, oper=oper)
                        ),
                    ),
                )
    new_devices = devices.build()
    return (
        state
        if new_devices is state.devices
        else dataclasses.replace(state, devices=new_devices)
    )


# ---------------------------------------------------------------------------
# L3: loopbacks, connected and local rows, neighbors, router id
# ---------------------------------------------------------------------------


def _bits(af: int) -> int:
    return 32 if af == AddressFamily.IPV4 else 128


def _connected_rows(
    dev: DeviceState, af: int, names: Iterable[str]
) -> tuple[Route, ...]:
    from netlab_sim._model.addressing import mask_for

    rows: list[Route] = []
    bits = _bits(af)
    for name in names:
        node = dev.interfaces.get(name)
        if node is None:
            continue
        if not l3_usable(node, af) and not (
            isinstance(node, LoopbackNode) and node.oper.oper == OperState.UP
        ):
            continue
        addrs = node.config.ipv4 if af == AddressFamily.IPV4 else node.config.ipv6
        for host, plen in addrs:
            if plen < bits and not isinstance(node, LoopbackNode):
                net = host & mask_for(plen, bits)
                rows.append(
                    Route(
                        (net, plen),
                        af,
                        CONNECTED,
                        CONNECTED_PROFILE.distance,
                        (Nexthop.via(name),),
                        distinguisher=(name,),
                    )
                )
            rows.append(
                Route(
                    (host, bits),
                    af,
                    LOCAL,
                    LOCAL_PROFILE.distance,
                    (Nexthop.receive(),),
                    distinguisher=(name,),
                )
            )
    return tuple(rows)


@record
class L3Interface:
    """Immutable ownership of derived rows and neighbors for one interface.

    CONNECTED/LOCAL rows belong to the interface in their distinguisher,
    including RECEIVE rows whose next hop deliberately has no interface.
    Keeping the previous contribution permits withdrawals after address or
    interface removal without searching the entire RIB or neighbor table.
    """

    rows: tuple[Route, ...]
    neighbors: tuple[tuple[tuple[int, int], int], ...]
    """((family, address), MAC) of each address the peer answers for."""
    peer: int | None
    loopback: bool
    generation: int
    usable_families: tuple[int, ...]


def _interface_neighbors(
    state: NetworkState, device: str, name: str
) -> tuple[tuple[tuple[tuple[int, int], int], ...], int | None]:
    from netlab_sim._model.addressing import mask_for

    dev = state.devices[device]
    node = dev.interfaces[name]
    if isinstance(node, LoopbackNode):
        return (), None
    if isinstance(node, EthernetNode):
        if node.config.aggregate_id is not None:
            return (), None
        peer = peer_endpoint(state, device, name)
        if peer is None:
            return (), None
        peer_l3 = l3_owner(state, peer[0], peer[1])
    else:  # PortChannel: peer bundle via any member
        peer_l3 = None
        for m in bundle_members(dev, name):
            pk = peer_bundle_key(state, device, m.name)
            if pk is not None:
                peer_l3 = state.devices[pk[0]].interfaces.get(pk[1])
                break
    if peer_l3 is None or isinstance(peer_l3, LoopbackNode):
        return (), None
    entries: dict[tuple[int, int], int] = {}
    for af in AFS:
        if not forwarding_enabled(node.config, af):
            continue
        bits = _bits(af)
        local_addrs = node.config.ipv4 if af == AddressFamily.IPV4 else node.config.ipv6
        peer_addrs = (
            peer_l3.config.ipv4 if af == AddressFamily.IPV4 else peer_l3.config.ipv6
        )
        for host, plen in local_addrs:
            mask = mask_for(plen, bits)
            for phost, _ in peer_addrs:
                if (phost & mask) == (host & mask):
                    entries[int(af), phost] = peer_l3.mac
        if af == AddressFamily.IPV6:
            entries[6, MacAddress(peer_l3.mac).link_local_int()] = peer_l3.mac
    return tuple(sorted(entries.items())), peer_l3.mac


def _replace_neighbors(
    old: NeighborTable | None,
    previous: PMap[str, L3Interface],
    current: PMap[str, L3Interface],
    names: list[str],
    full: bool,
) -> NeighborTable:
    if full or old is None:
        entries = {}
        peers = {}
        for name in names:
            contribution = current.get(name)
            if contribution is not None:
                for (af, address), mac in contribution.neighbors:
                    entries[name, af, address] = mac
                if contribution.peer is not None:
                    peers[name] = contribution.peer
        result = NeighborTable(PMap(entries), PMap(peers))
        return old if old is not None and old == result else result
    entries = old.entries.builder()
    peers = old.peers.builder()
    for name in names:
        before = previous.get(name)
        after = current.get(name)
        if before is after:
            continue
        wanted = dict(after.neighbors) if after is not None else {}
        if before is not None:
            for (af, address), _ in before.neighbors:
                if (af, address) not in wanted:
                    entries.remove((name, af, address))
        for (af, address), mac in wanted.items():
            if entries.get((name, af, address)) != mac:
                entries.set((name, af, address), mac)
        peer = after.peer if after is not None else None
        if peer is None:
            peers.remove(name)
        elif peers.get(name) != peer:
            peers.set(name, peer)
    new_entries, new_peers = entries.build(), peers.build()
    return (
        old
        if new_entries is old.entries and new_peers is old.peers
        else NeighborTable(new_entries, new_peers)
    )


def _router_id(dev: DeviceState) -> int:
    if dev.config.router_id is not None:
        return dev.config.router_id
    best = 0
    for node in dev.interfaces.values():
        if isinstance(node, LoopbackNode):
            for host, _ in node.config.ipv4:
                best = max(best, host)
    return best


def derive_l3(
    state: NetworkState,
    now: SimTime,
    targets: Iterable[str | tuple[str, frozenset[str]]] | None = None,
) -> NetworkState:
    """Derive full devices or selected interfaces; full targets dominate scopes.

    The contribution index lives in the immutable tree, so forks and pure
    calls need no runtime cache. An uninitialized device takes the full path.
    """
    scopes: dict[str, set[str] | None] = {}
    for target in state.devices if targets is None else targets:
        if isinstance(target, str):
            scopes[target] = None
        else:
            device, interfaces = target
            if device not in scopes:
                scopes[device] = set(interfaces)
            elif (scope := scopes[device]) is not None:
                scope.update(interfaces)
    devices = state.devices.builder()
    for device in sorted(scopes):
        dev = devices.get(device)
        if dev is None:
            continue
        scope = scopes[device]
        full = scope is None or dev.l3_interfaces is None
        previous: PMap[str, L3Interface] = (
            dev.l3_interfaces if dev.l3_interfaces is not None else PMap()
        )
        if scope is None or dev.l3_interfaces is None:
            names = sorted(set(dev.interfaces) | set(previous))
        else:
            names = sorted(scope)
        new_dev = dev
        ifaces = dev.interfaces.builder()
        loopback_changed = full
        for name in names:
            node = dev.interfaces.get(name)
            before = previous.get(name)
            if before is not None and before.loopback:
                loopback_changed = True  # includes a removed/replaced loopback
            if isinstance(node, LoopbackNode):
                loopback_changed = True
                oper = derive_loopback(node.config, dev.config.enabled, node.oper, now)
                if oper is not node.oper:
                    ifaces.set(name, dataclasses.replace(node, oper=oper))
        new_ifaces = ifaces.build()
        if new_ifaces is not dev.interfaces:
            new_dev = dataclasses.replace(new_dev, interfaces=new_ifaces)
        contributions = previous.builder()
        local_state = _with_device(state, device, new_dev)
        for name in names:
            node = new_dev.interfaces.get(name)
            if node is None:
                contributions.remove(name)
                continue
            rows = tuple(r for af in AFS for r in _connected_rows(new_dev, af, (name,)))
            neighbors, peer = _interface_neighbors(local_state, device, name)
            contribution = L3Interface(
                rows,
                neighbors,
                peer,
                isinstance(node, LoopbackNode),
                node.generation,
                tuple(af for af in AFS if l3_usable(node, af)),
            )
            contributions.set(name, canon(previous.get(name), contribution))
        current = contributions.build()
        ribs = new_dev.ribs.builder()
        for af in AFS:
            rib = new_dev.ribs.get(af) or RibState.empty(af)
            rows = tuple(
                r
                for name in names
                if (c := current.get(name)) is not None
                for r in c.rows
                if r.af == af
            )
            if full:
                rib2 = rib_apply(
                    rib,
                    sync=(CONNECTED, tuple(r for r in rows if r.source == CONNECTED)),
                )
                rib2 = rib_apply(
                    rib2, sync=(LOCAL, tuple(r for r in rows if r.source == LOCAL))
                )
            else:
                wanted = {r.key for r in rows}
                delete = tuple(
                    r.key
                    for name in names
                    if (c := previous.get(name)) is not None
                    for r in c.rows
                    if r.af == af and r.key not in wanted
                )
                rib2 = rib_apply(rib, add=rows, delete=delete)
            if rib2 is not rib or af not in new_dev.ribs:
                ribs.set(af, rib2)
        new_ribs = ribs.build()
        if new_ribs is not new_dev.ribs:
            new_dev = dataclasses.replace(new_dev, ribs=new_ribs)
        neighbors = _replace_neighbors(dev.neighbors, previous, current, names, full)
        if neighbors is not new_dev.neighbors:
            new_dev = dataclasses.replace(new_dev, neighbors=neighbors)
        if loopback_changed:
            rid = _router_id(new_dev)
            if rid != new_dev.oper.router_id:
                new_dev = dataclasses.replace(
                    new_dev, oper=dataclasses.replace(new_dev.oper, router_id=rid)
                )
        new_dev = _derive_srv6_local(new_dev, scope)
        if current is not dev.l3_interfaces:
            new_dev = dataclasses.replace(new_dev, l3_interfaces=current)
        if new_dev is not dev:
            devices.set(device, new_dev)
    new_devices = devices.build()
    return (
        state
        if new_devices is state.devices
        else dataclasses.replace(state, devices=new_devices)
    )


def _derive_srv6_local(dev: DeviceState, scope: set[str] | None) -> DeviceState:
    db = dev.srv6_sids
    if db is None:
        # An explicit removal of the SR-DB must withdraw its old contribution.
        rib = dev.ribs.get(AddressFamily.IPV6)
        if rib is None or not rib.rows_of(SRV6_LOCAL):
            return dev
        new_rib = rib_apply(rib, sync=(SRV6_LOCAL, ()))
        return dataclasses.replace(dev, ribs=dev.ribs.set(AddressFamily.IPV6, new_rib))
    sids = db.sids
    rows = []
    for value, sid in db.sids.sorted_items():
        if (
            sid.behavior == srv6.END_X
            and not sid.persistent
            and (scope is None or sid.interface in scope)
        ):
            node = (
                dev.interfaces.get(sid.interface) if sid.interface is not None else None
            )
            neighbors = dev.neighbors
            up = bool(
                node is not None
                and dev.config.enabled
                and l3_usable(node, AddressFamily.IPV6)
                and neighbors is not None
                and (
                    neighbors.peer_mac(sid.interface)
                    if sid.nexthop is None
                    else neighbors.mac(sid.interface, 6, sid.nexthop)
                )
                is not None
            )
            if up != sid.adjacency_up:
                sid = dataclasses.replace(sid, adjacency_up=up)
                sids = sids.set(value, sid)
        if dev.config.enabled and sid.adjacency_up:
            rows.append(
                Route(
                    (value, sid.length),
                    AddressFamily.IPV6,
                    SRV6_LOCAL,
                    0,
                    (Nexthop(special=SRV6_LOCAL_NH, behavior=sid),),
                )
            )
    if dev.config.enabled:
        # Only installed rows suppress the cover. An unusable or deleted
        # adjacency leaves its range covered by SID_UNKNOWN again.
        unknown = srv6.unknown_prefixes(db, (row.prefix for row in rows))
        rows.extend(
            Route(
                prefix,
                AddressFamily.IPV6,
                SRV6_LOCAL,
                0,
                (Nexthop(special=UNREACHABLE),),
                distinguisher=('unknown',),
            )
            for prefix in unknown
        )
    rib = dev.ribs.get(AddressFamily.IPV6) or RibState.empty(AddressFamily.IPV6)
    new_rib = rib_apply(rib, sync=(SRV6_LOCAL, tuple(rows)))
    if new_rib is rib and sids is db.sids:
        return dev
    return dataclasses.replace(
        dev,
        ribs=dev.ribs.set(AddressFamily.IPV6, new_rib),
        srv6_sids=db if sids is db.sids else dataclasses.replace(db, sids=sids),
    )


def _with_device(state: NetworkState, name: str, dev: DeviceState) -> NetworkState:
    return (
        state
        if state.devices.get(name) is dev
        else dataclasses.replace(state, devices=state.devices.set(name, dev))
    )


# ---------------------------------------------------------------------------
# FIB
# ---------------------------------------------------------------------------


class DeviceContext:
    """``ResolutionContext`` over one device of a state."""

    __slots__ = ('state', 'dev', 'ready_interfaces')

    def __init__(
        self, state: NetworkState, device: str, *, programming: bool = False
    ) -> None:
        self.state = state
        self.dev = state.devices[device]
        self.ready_interfaces = self.dev.l3_interfaces if programming else None

    @property
    def srv6_policies(self) -> srv6.Srv6Policies | None:
        return self.dev.srv6_policies

    def interface_exists(self, name: str) -> bool:
        return self.interface_generation(name) is not None

    def interface_generation(self, name: str) -> int | None:
        node = (
            self.ready_interfaces.get(name)
            if self.ready_interfaces is not None
            else self.dev.interfaces.get(name)
        )
        return node.generation if node is not None else None

    def l3_usable(self, name: str, af: int) -> bool:
        if self.ready_interfaces is not None:
            ready = self.ready_interfaces.get(name)
            return ready is not None and af in ready.usable_families
        node = self.dev.interfaces.get(name)
        return node is not None and l3_usable(node, af)

    def neighbor_mac(self, interface: str, af: int, address: int) -> int | None:
        nt = self.dev.neighbors
        return None if nt is None else nt.mac(interface, af, address)

    def peer_mac(self, interface: str) -> int | None:
        nt = self.dev.neighbors
        return None if nt is None else nt.peer_mac(interface)

    def rib(self, af: int) -> RibState:
        return self.dev.ribs.get(af) or RibState.empty(af)


def _install_scoped_fibs(
    dev: DeviceState, ctx: DeviceContext, af: int, policy: ResolutionPolicy, epoch: int
) -> DeviceState:
    """Resolve this family's scoped oracle rows with the same ready interfaces."""
    old = dev.scoped_fibs if dev.scoped_fibs is not None else PMap()
    built = old.builder()
    ready = dev.scoped_routes
    for key in old:
        if key[1] == af and (ready is None or key not in ready):
            built.remove(key)
    if ready is not None:
        original = ctx.dev
        for key in ready:
            if key[1] != af:
                continue
            # Replace only the oracle rows. Connected and local routes also
            # resolve in this context, against both of its address families.
            mask = key[0]
            ribs = original.ribs.builder()
            for family in AFS:
                rib = original.ribs.get(family) or RibState.empty(family)
                ribs.set(family, rib_apply(rib, sync=(IGP_CLIENT, ready[mask, family])))
            ctx.dev = dataclasses.replace(original, ribs=ribs.build())
            previous = old.get(key)
            version = 1 if previous is None else previous.version + 1
            fib, _ = resolve_fib(ctx.rib(af), ctx, policy, version, epoch, previous)
            if fib is not previous:
                built.set(key, fib)
        ctx.dev = original
    result = built.build()
    scoped = result if result else None
    return (
        dev
        if scoped is dev.scoped_fibs
        else dataclasses.replace(dev, scoped_fibs=scoped)
    )


def derive_fib(
    state: NetworkState, targets: Iterable[tuple[str, int]] | None = None
) -> NetworkState:
    from netlab_sim._model import nht

    if targets is None:
        targets = [(d, af) for d, _ in state.devices.sorted_items() for af in AFS]
    targets = tuple(sorted(targets))
    # Validate against one input snapshot before installing any device's FIB.
    validated = {
        d: srv6.derive_policy_states(state, d)
        for d in sorted({d for d, _ in targets})
        if d in state.devices and state.devices[d].srv6_policies is not None
    }
    devices = state.devices.builder()
    for device, af in targets:
        dev = devices.get(device)
        if dev is None:
            continue
        policy = dev.config.resolution_policy or ResolutionPolicy()
        old = dev.fibs.get(af)
        epoch = dev.resolver_input_epoch.get(af, 0)
        prev_outcome = dev.resolver_outcomes.get(af)
        if (
            old is not None
            and prev_outcome is not None
            and prev_outcome.processed_epoch == epoch
        ):
            if dev.nht is not None and dev.nht.registrations:
                refreshed = nht.refresh(_with_device(state, device, dev), device, af)
                devices.set(device, refreshed.devices[device])
            continue  # inputs unchanged; new registrations may still need answers
        if device in validated:
            dev = dataclasses.replace(dev, srv6_policies=validated[device])
        ctx = DeviceContext(_with_device(state, device, dev), device, programming=True)
        version = (old.version + 1) if old is not None else 1
        fib, outcome = resolve_fib(ctx.rib(af), ctx, policy, version, epoch, old)
        new_dev = dev
        if fib is not old:
            new_dev = dataclasses.replace(new_dev, fibs=new_dev.fibs.set(af, fib))
        if prev_outcome != outcome:
            new_dev = dataclasses.replace(
                new_dev, resolver_outcomes=new_dev.resolver_outcomes.set(af, outcome)
            )
        if dev.scoped_routes is not None or dev.scoped_fibs is not None:
            new_dev = _install_scoped_fibs(new_dev, ctx, af, policy, epoch)
        if new_dev.installed_eligibility is not dev.ready_eligibility:
            new_dev = dataclasses.replace(
                new_dev, installed_eligibility=dev.ready_eligibility
            )
        if new_dev.srv6_policies is not None:
            table = new_dev.srv6_policies
            installed = new_dev.fibs.get(AddressFamily.IPV6)
            table = dataclasses.replace(
                table,
                states=PMap(
                    (
                        key,
                        canon(
                            table.states[key],
                            dataclasses.replace(
                                value,
                                programming='INSTALLED'
                                if all(
                                    new_dev.resolver_outcomes.get(family) is not None
                                    and new_dev.resolver_outcomes[
                                        family
                                    ].processed_epoch
                                    == new_dev.resolver_input_epoch.get(family, 0)
                                    for family in AFS
                                )
                                else 'PENDING',
                                programmed_version=installed.version
                                if installed
                                else 0,
                            ),
                        ),
                    )
                    for key, value in table.states.sorted_items()
                ),
            )
            new_dev = dataclasses.replace(
                new_dev, srv6_policies=canon(dev.srv6_policies, table)
            )
        if new_dev.nht is not None and new_dev.nht.registrations:
            refreshed = nht.refresh(_with_device(state, device, new_dev), device, af)
            new_dev = refreshed.devices[device]
        if new_dev != devices[device]:
            devices.set(device, new_dev)
    new_devices = devices.build()
    return (
        state
        if new_devices is state.devices
        else dataclasses.replace(state, devices=new_devices)
    )


# ---------------------------------------------------------------------------
# Resolver input epochs
# ---------------------------------------------------------------------------


def _nht_interfaces_changed(old: DeviceState, new: DeviceState) -> bool:
    if old.interfaces is new.interfaces:
        return False
    change = diff_pmap(old.interfaces, new.interfaces)
    return bool(change.added or change.removed) or any(
        old.interfaces[name].generation != new.interfaces[name].generation
        or any(
            l3_usable(old.interfaces[name], af) != l3_usable(new.interfaces[name], af)
            for af in AFS
        )
        for name in change.changed
    )


def _resolver_interfaces_changed(old: DeviceState, new: DeviceState) -> bool:
    if old.l3_interfaces is new.l3_interfaces:
        return False
    change = diff_pmap(old.l3_interfaces, new.l3_interfaces)
    if old.l3_interfaces is None or new.l3_interfaces is None:
        affected = set(change.keys)
    else:
        affected = set(change.added + change.removed)
        affected.update(
            name
            for name in change.changed
            if old.l3_interfaces[name].usable_families
            != new.l3_interfaces[name].usable_families
        )
    if not affected:
        return False
    # Published Open/R host routes use the port even when it is down.
    # Only adding or removing that port changes their resolution.
    return srv6.validates_policies(new) or any(
        nh.interface in affected
        and (
            route.source != OPEN_R
            or not route.igp_host
            or nh.interface in change.added
            or nh.interface in change.removed
        )
        for rib in new.ribs.values()
        for shard in rib.shards.values()
        for route in shard.values()
        for nh in route.nexthops
    )


def resolver_config_changed(old: DeviceConfig, new: DeviceConfig) -> bool:
    return (
        old.resolution_policy != new.resolution_policy
        or old.srv6_source != new.srv6_source
        or old.srv6_hop_limit != new.srv6_hop_limit
        or old.srdb_source != new.srdb_source
    )


def bump_epochs(old: NetworkState, new: NetworkState) -> NetworkState:
    """Advance the resolver input epoch of every (device, AF) whose FIB
    inputs (rows, interfaces, neighbors, config, load balancers) differ
    between *old* and *new*, unless the epoch already advanced in *new*
    (idempotent across a transaction that bumped it itself). Also maintain
    the interface membership index at this common commit boundary."""
    if old.devices is new.devices and old.links is new.links:
        return new
    consumer_index = srv6.consumer_index(old, new)
    if consumer_index is not new.srv6_consumers:
        new = dataclasses.replace(new, srv6_consumers=consumer_index)
    devices = new.devices.builder()
    refresh_nht: list[str] = []
    changes = diff_pmap(old.devices, new.devices, by_identity=True)
    consumers = srv6.consumers_affected(old, new)
    for name in sorted(set(changes.added + changes.changed) | consumers):
        dev = new.devices[name]
        if dev.config.srdb_source is not None:
            srv6.agent_srdb_view(dev)
        index = _interface_index(dev)
        if index is not dev.interface_index:
            dev = dataclasses.replace(dev, interface_index=index)
            devices.set(name, dev)
        odev = old.devices.get(name)
        all_changed = (
            odev is None
            or odev.neighbors != dev.neighbors
            or resolver_config_changed(odev.config, dev.config)
            or odev.load_balancers != dev.load_balancers
            or odev.srv6_sids != dev.srv6_sids
            or srv6.policy_inputs(odev.srv6_policies)
            != srv6.policy_inputs(dev.srv6_policies)
            or name in consumers
        )
        epochs = dev.resolver_input_epoch
        # A row of one family may resolve recursively through the other
        # family's RIB, so any RIB change is an input of both resolvers.
        any_rib_changed = odev is None or any(
            (odev.ribs.get(af) is not dev.ribs.get(af))
            and odev.ribs.get(af) != dev.ribs.get(af)
            for af in AFS
        )
        dirty = (
            all_changed
            or any_rib_changed
            or (odev is not None and odev.scoped_routes is not dev.scoped_routes)
            or (
                odev is not None and odev.ready_eligibility is not dev.ready_eligibility
            )
            or (odev is not None and _resolver_interfaces_changed(odev, dev))
        )
        for af in AFS:
            old_epoch = odev.resolver_input_epoch.get(af, 0) if odev is not None else 0
            if epochs.get(af, 0) != old_epoch:
                continue  # already advanced in this transaction
            if dirty:
                epochs = epochs.set(af, old_epoch + 1)
        if epochs is not dev.resolver_input_epoch:
            devices.set(name, dataclasses.replace(dev, resolver_input_epoch=epochs))
        if (
            dev.nht is not None
            and dev.nht.registrations
            and (dev.config.enabled or dev.oper.failure_reported)
            and (
                epochs is not dev.resolver_input_epoch
                or (odev is not None and _nht_interfaces_changed(odev, dev))
            )
        ):
            refresh_nht.append(name)
    built = devices.build()
    result = new if built is new.devices else dataclasses.replace(new, devices=built)
    # Validation is observable immediately; the FIB kind alone programs actions.
    updates = result.devices.builder()
    for name in sorted(consumers):
        dev = result.devices[name]
        pending = any(
            dev.resolver_outcomes.get(af) is None
            or dev.resolver_outcomes[af].processed_epoch
            != dev.resolver_input_epoch.get(af, 0)
            for af in AFS
        )
        if not pending:
            continue
        table = srv6.derive_policy_states(result, name)
        if table is not dev.srv6_policies:
            updates.set(name, dataclasses.replace(dev, srv6_policies=table))
    built = updates.build()
    if built is not result.devices:
        result = dataclasses.replace(result, devices=built)
    # NHT observes RIB inputs immediately even when FIB programming is delayed.
    # A change confined to nht never enters all_changed/any_rib_changed above.
    if refresh_nht:
        from netlab_sim._model import nht

        for name in refresh_nht:
            result = nht.refresh(result, name)
    return result


# ---------------------------------------------------------------------------
# converge
# ---------------------------------------------------------------------------

Sources = Iterable[Callable[[NetworkState, SimTime], NetworkState]]
DEFAULT_CONVERGENCE_ITERATIONS = 20


class ConvergenceLimit(RuntimeError):
    """Clock-free preparation did not reach a fixed point within its limit."""


def converge(
    state: NetworkState,
    now: SimTime,
    sources: Sources = (),
    placement: Callable[[NetworkState], NetworkState] | None = None,
    max_iterations: int = DEFAULT_CONVERGENCE_ITERATIONS,
) -> NetworkState:
    """Clock-free convergence: run every kind in order, repeat until stable.

    ``sources`` are RouteSources (pure functions of the tree, e.g. the
    oracle IGP) run in the IGP slot; ``placement`` is the PLACEMENT kind.
    """
    for _ in range(max_iterations):
        before = state
        state = derive_carrier(state, now)
        state = derive_lag(state, now)
        state = derive_l3(state, now)
        for source in sources:
            state = source(state, now)
        state = bump_epochs(before, state)
        state = derive_fib(state)
        if placement is not None:
            state = placement(state)
        if state is before:
            return state
    raise ConvergenceLimit('converge() did not reach a fixed point')


__all__ = [
    'AFS',
    'AGENT',
    'CARRIER',
    'FIB',
    'IGP',
    'L3',
    'LAG',
    'PLACEMENT',
    'TRANSPORT',
    'DeviceContext',
    'converge',
    'derive_carrier',
    'derive_fib',
    'derive_l3',
    'derive_lag',
    'link_capacity',
    'link_of',
    'peer_endpoint',
    'peer_bundle_key',
    'bundle_members',
    'l3_owner',
    'has_global_address',
    'AdminState',
    'Fib',
]
