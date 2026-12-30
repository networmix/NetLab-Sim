"""Data-plane records: adjacencies, next-hop groups, FIB entries, neighbors."""

from __future__ import annotations

from dataclasses import field
from typing import Any

from netlab_sim._model.contracts import CONNECTED
from netlab_sim._model.links import (  # noqa: F401  (re-exported drop reasons)
    LINK_DOWN,
    RX_DOWN,
)
from netlab_sim._model.lpm import FrozenPrefixTable
from netlab_sim._model.state import PMap, empty_pmap, record
from netlab_sim.bgp import ordered_hops

# FIB actions
FORWARD = 1
RECEIVE = 2
DROP_BLACKHOLE = 3
DROP_UNREACHABLE = 4
DROP_PROHIBIT = 5
SRV6_LOCAL = 6

DROP_ACTIONS = frozenset({DROP_BLACKHOLE, DROP_UNREACHABLE, DROP_PROHIBIT})

# Drop reasons (strings so traces and reports read naturally).
IFACE_DOWN = 'IFACE_DOWN'
MAC_MISMATCH = 'MAC_MISMATCH'
UNSUPPORTED_ETHERTYPE = 'UNSUPPORTED_ETHERTYPE'
VLAN_UNSUPPORTED = 'VLAN_UNSUPPORTED'
NO_ROUTE = 'NO_ROUTE'
TTL_EXPIRED = 'TTL_EXPIRED'
EGRESS_DOWN = 'EGRESS_DOWN'
ELEMENT_DROP = 'ELEMENT_DROP'
HARD_DRAIN = 'HARD_DRAIN'
ADJ_UNRESOLVED = 'ADJ_UNRESOLVED'
MTU_EXCEEDED = 'MTU_EXCEEDED'
LOOP = 'LOOP'
CONGESTION = 'CONGESTION'
POLICY_DOWN = 'POLICY_DOWN'
NO_SOURCE = 'NO_SOURCE'

ACTION_DROP_REASON = {
    DROP_BLACKHOLE: 'DROP_BLACKHOLE',
    DROP_UNREACHABLE: 'DROP_UNREACHABLE',
    DROP_PROHIBIT: 'DROP_PROHIBIT',
}

Prefix = tuple[int, int]
"""``(network_int, prefix_len)``."""


@record
class Adjacency:
    """One resolved forwarding leg."""

    interface: str
    nexthop: int | None
    mac: int | None
    weight: int = 1
    encap: Any = None
    af: int | None = None
    """Family of ``nexthop`` when it differs from the entry's (RFC 8950)."""


@record
class NexthopGroup:
    id: int
    adjacencies: tuple[Adjacency, ...]

    @property
    def weights(self) -> tuple[int, ...]:
        return tuple(a.weight for a in self.adjacencies)


@record
class DependsOn:
    """Everything the resolver consulted, including failed lookups."""

    prefixes: tuple[tuple[int, int, int], ...] = ()
    """``(af, network_int, prefix_len)`` of RIB prefixes queried."""
    lookups: tuple[tuple[int, int], ...] = ()
    """``(af, address_int)`` of recursive lookups performed (hits and misses)."""
    interfaces: tuple[str, ...] = ()


@record
class FibEntry:
    prefix: Prefix
    action: int
    group_id: int | None = None
    contributing: tuple[Any, ...] = ()
    """Row keys of the rows that produced this entry."""
    depends_on: DependsOn = field(default_factory=DependsOn)
    program: Any = None
    """SR action program; ``None`` for plain forwarding."""
    sid: Any = field(default=None, repr=False)
    """LocalSid for SRV6_LOCAL; not part of the repr."""

    @property
    def connected(self) -> bool:
        # A resolver group has one route source. An interface-only static
        # next hop means the peer, not neighbor discovery for the destination.
        return bool(self.contributing and self.contributing[0][2] == CONNECTED)

    def connected_unicast(self, af: int, address: int) -> bool:
        network, length = self.prefix
        if af == 4 and length < 31:
            return address != network and address != network + (1 << (32 - length)) - 1
        return True


@record
class Fib:
    af: int
    version: int
    entries: FrozenPrefixTable[FibEntry]
    groups: PMap[int, NexthopGroup] = field(default_factory=empty_pmap)
    policy_programs: PMap[tuple[int, int], Any] = field(
        default_factory=empty_pmap, repr=False
    )
    steering: tuple[Any, ...] = field(default=(), repr=False)

    def lookup(self, addr: int) -> FibEntry | None:
        match = self.entries.lookup(addr)
        return None if match is None else match[2]

    def group(self, entry: FibEntry) -> NexthopGroup | None:
        return None if entry.group_id is None else self.groups[entry.group_id]


NeighborKey = tuple[str, int, int]
"""``(interface name, address family, address_int)``: the family tells equal numbers
apart, and the interface scopes link-local addresses."""


@record
class NeighborTable:
    entries: PMap[NeighborKey, int] = field(default_factory=empty_pmap)
    """(interface, family, address) → MAC (numbered peers and link-local)."""
    peers: PMap[str, int] = field(default_factory=empty_pmap)
    """Interface → MAC of its point-to-point peer (interface-only next-hops)."""

    def mac(self, interface: str, af: int, address: int) -> int | None:
        return self.entries.get((interface, af, address))

    def peer_mac(self, interface: str) -> int | None:
        return self.peers.get(interface)


# ---------------------------------------------------------------------------
# Action program
# ---------------------------------------------------------------------------

from typing import Protocol  # noqa: E402

from netlab_sim._model.hashing import (  # noqa: E402
    BalancerKind,
    LoadBalancer,
    flow_label_for,
)
from netlab_sim._model.packets import (  # noqa: E402
    AFTER_DECAP,
    AFTER_ENCAP,
    ETHERTYPE_IPV4,
    ETHERTYPE_IPV6,
    ORIGINATED,
    TRANSIT,
    EthernetFrame,
    FlowKey,
    IPPacket,
    IPv4Packet,
    IPv6Packet,
    L4Header,
    decapsulate,
    encapsulate,
    ip_size,
    validate_chain,
)

TRANSMIT = 'TRANSMIT'
DELIVER = 'DELIVER'
DROP = 'DROP'
SRV6_UNSUPPORTED = 'SRV6_UNSUPPORTED'

from netlab_sim._model.srv6 import (  # noqa: E402
    END,
    END_B6_ENCAPS_RED,
    END_DT46,
    END_X,
    FALLBACK_DROP,
    NEXT_CSID,
    PSP,
    SID_UNKNOWN,
    SRH_MALFORMED,
    SRH_SL_NONZERO,
    UPPER_LAYER_NOT_ALLOWED,
    USD,
    LocalSid,
    PolicyByClass,
    PolicyRef,
    Srv6Encap,
)
from netlab_sim._model.srv6_compress import csid_arg, shift_csid  # noqa: E402

RELOOKUP = 'RELOOKUP'
CROSS_CONNECT = 'CROSS_CONNECT'
DECAP_LOOKUP = 'DECAP_LOOKUP'
POLICY_ENCAP = 'POLICY_ENCAP'


class DeviceView(Protocol):
    """What the forward step may ask about one device."""

    name: str

    def enabled(self) -> bool: ...

    def local_repair(self) -> bool: ...

    def blocked(self) -> str | None: ...

    def excluded_egress(self, name: str) -> bool: ...

    def interface(self, name: str) -> Any: ...

    def fib(self, af: int) -> Fib | None: ...

    def neighbor_mac(self, interface: str, af: int, address: int) -> int | None: ...

    def peer_owns_address(
        self, endpoint: tuple[str, str], af: int, address: int
    ) -> bool: ...

    def load_balancer(self, kind: int) -> LoadBalancer: ...

    def active_members(self, port_channel: str) -> tuple[str, ...]: ...

    def link_for(self, interface: str) -> tuple[Any, tuple[str, str]] | None:
        """``(LinkNode, peer endpoint)`` for an Ethernet, or ``None``."""
        ...

    def endpoint_usable(self, endpoint: tuple[str, str]) -> tuple[bool, bool]:
        """``(admin up, device enabled)`` of a remote endpoint."""
        ...

    def peer_mac(self, interface: str) -> int | None:
        """MAC of the port at the other end of *interface*'s link, or ``None``."""
        ...

    def srv6_source(self) -> int | None:
        """Default SRv6 outer source: the configured one, else the lowest
        loopback IPv6 address, else ``None``."""
        ...

    def srv6_hop_limit(self) -> int:
        """Hop limit of the outer header this device's encapsulations write."""
        ...


@record
class StepResult:
    outcome: str
    reason: str | None = None
    egress: str | None = None
    member: str | None = None
    link_id: str | None = None
    edge_id: int | None = None
    peer: tuple[str, str] | None = None
    packet: Any = None
    """Packet as transmitted (TTL decremented) or delivered."""
    mac_dst: int | None = None
    mac_src: int | None = None


@record
class SidResult:
    """A pure local action's explicit continuation, shared with the resolver."""

    action: str
    packet: IPPacket | None = None
    adjacency: Adjacency | None = None
    reason: str | None = None


def local_sid(packet: IPPacket, sid: LocalSid | None) -> SidResult:
    """RFC 8986 sections 4.1, 4.2, 4.8, 4.14, 4.16; RFC 9800 section 4.1.

    Does no FIB, neighbor or interface lookup. In particular End.X returns
    CROSS_CONNECT even if its updated DA matches another local SID. POLICY_ENCAP
    moves on to the next segment; the caller then applies the SID's policy.
    """
    if validate_chain(packet) is not None or not isinstance(packet, IPv6Packet):
        return SidResult(DROP, reason=SRH_MALFORMED)
    if sid is None or sid.behavior not in (END, END_X, END_DT46, END_B6_ENCAPS_RED):
        return SidResult(DROP, reason=SRV6_UNSUPPORTED)
    if sid.flavors & ~(PSP | USD | NEXT_CSID) or (
        sid.behavior in (END_DT46, END_B6_ENCAPS_RED) and sid.flavors & (PSP | USD)
    ):
        return SidResult(DROP, reason=SRV6_UNSUPPORTED)
    cross = sid.behavior == END_X
    adjacency = (
        Adjacency(sid.interface, sid.nexthop, None, af=6)
        if cross and sid.interface is not None
        else None
    )
    if cross and adjacency is None:
        return SidResult(DROP, reason=ADJ_UNRESOLVED)
    onward = (
        CROSS_CONNECT
        if cross
        else POLICY_ENCAP
        if sid.behavior == END_B6_ENCAPS_RED
        else RELOOKUP
    )
    if sid.flavors & NEXT_CSID:
        # RFC 9800 section 4.1.1 N01-N09 runs even without an SRH, before SL.
        try:
            arg = csid_arg(packet.dst, sid.structure)
        except ValueError:
            return SidResult(DROP, reason=SRH_MALFORMED)
        if arg:
            if sid.behavior == END_DT46:
                return SidResult(DROP, reason=SRH_MALFORMED)
            if packet.hop_limit <= 1:
                return SidResult(DROP, reason=TTL_EXPIRED)
            try:
                da, _ = shift_csid(packet.dst, sid.structure)
            except ValueError:
                return SidResult(DROP, reason=SRH_MALFORMED)
            packet = dataclasses.replace(packet, dst=da, hop_limit=packet.hop_limit - 1)
            return SidResult(onward, packet, adjacency)
    srh = packet.srh
    sl = 0 if srh is None else srh.segments_left
    if sid.behavior == END_DT46:
        if sl != 0:
            return SidResult(DROP, reason=SRH_SL_NONZERO)
    elif sl != 0:
        assert srh is not None
        if packet.hop_limit <= 1:
            return SidResult(DROP, reason=TTL_EXPIRED)
        # RFC 8754 section 4.3.1 permits reduced SRH SL = LE + 1.
        sl -= 1
        pop = sl == 0 and bool(sid.flavors & PSP)
        packet = dataclasses.replace(
            packet,
            dst=srh.entries[sl],
            hop_limit=packet.hop_limit - 1,
            srh=None if pop else dataclasses.replace(srh, segments_left=sl),
            next_header=srh.next_header if pop else packet.next_header,
        )
        return SidResult(onward, packet, adjacency)
    elif not sid.flavors & USD:
        return SidResult(DROP, reason=UPPER_LAYER_NOT_ALLOWED)
    try:
        inner = decapsulate(packet)
    except ValueError as error:
        return SidResult(DROP, reason=str(error))
    return SidResult(CROSS_CONNECT if cross else DECAP_LOOKUP, inner, adjacency)


def steering_policy(view: DeviceView, packet: IPPacket) -> PolicyRef | None:
    """Match the installed ingress table (RFC 9256 section 8.6)."""
    if isinstance(packet, IPv6Packet) and isinstance(
        packet.payload, (IPv4Packet, IPv6Packet)
    ):
        return None
    from netlab_sim._model.addressing import mask_for

    fib = view.fib(6)
    af = 4 if isinstance(packet, IPv4Packet) else 6
    key = FlowKey.from_packet(packet)
    for rule in fib.steering if fib else ():
        if rule.af is not None and rule.af != af:
            continue
        if (
            rule.dst is not None
            and packet.dst & mask_for(rule.dst[1], 32 if af == 4 else 128)
            != rule.dst[0]
        ):
            continue
        if rule.dscp is not None and rule.dscp != packet.dscp:
            continue
        if rule.sport is not None and (
            not isinstance(packet.payload, L4Header) or rule.sport != key.sport
        ):
            continue
        return PolicyRef(*rule.policy)
    return None


class Selection(Protocol):
    """Choose among weighted options of a domain."""

    def __call__(
        self,
        domain: str,
        key: FlowKey,
        weights: tuple[int, ...],
        alike: tuple[int, ...] = (),
        /,
    ) -> int:
        """``alike`` has for each option the first one equal to it, if known."""
        ...


def _select(
    view: DeviceView,
    domain: str,
    packet: IPPacket,
    weights: tuple[int, ...],
    select: Selection | None,
) -> int:
    key = FlowKey.from_packet(packet)
    if select is not None:
        return select(domain, key, weights)
    kind = BalancerKind.AGGREGATE_PORT if domain == 'lag' else BalancerKind.ECMP
    return view.load_balancer(kind).select(key, weights)


def steer(
    view: DeviceView,
    packet: IPPacket,
    *,
    policy: PolicyRef | None = None,
    select: Selection | None = None,
) -> Srv6Encap | str | None:
    """Resolve an ingress override/table against installed policy programs."""
    ref = policy if policy is not None else steering_policy(view, packet)
    if ref is None:
        return None
    fib = view.fib(6)
    program = fib.policy_programs.get((ref.color, ref.endpoint)) if fib else None
    if program is None:
        return POLICY_DOWN
    if not program.lists:
        # The rule is consumed; ordinary lookup cannot match it again. Down
        # IGP policy next hops are also excluded by the RIB compiler.
        return POLICY_DOWN if program.fallback == FALLBACK_DROP else None
    return _select_list(view, packet, program.lists, select, whole=True)


def _select_list(
    view: DeviceView,
    packet: IPPacket,
    lists: tuple[tuple[Srv6Encap, int], ...],
    select: Selection | None,
    whole: bool = False,
) -> Srv6Encap:
    """Pick a segment list. Local repair first drops those that cannot leave.

    A selection among the *whole* lists of a policy also learns which are alike.
    """
    if len(lists) > 1 and view.local_repair():
        usable = live_policy_starts(view, lists)
        lists = tuple(item for item in lists if item[0].entries[0] in usable) or lists
    choices, weights = zip(*lists, strict=True)
    if whole and select is not None:
        same: dict[Srv6Encap, int] = {}
        alike = tuple(same.setdefault(c, i) for i, c in enumerate(choices))
        key = FlowKey.from_packet(packet)
        return choices[select('lists', key, weights, alike)]
    return choices[_select(view, 'policy', packet, weights, select)]


def binding_lists(fib: Fib | None, sid: LocalSid) -> tuple[tuple[Srv6Encap, int], ...]:
    """The lists an installed binding SID can apply to the packet."""
    policy = sid.policy
    if fib is None or policy is None:
        return ()
    program = fib.policy_programs.get(policy)
    return () if program is None else program.lists


def live_policy_starts(
    view: DeviceView, lists: tuple[tuple[Srv6Encap, int], ...]
) -> set[int]:
    """The first SIDs that local repair can forward using this installed FIB."""
    starts = {encap.entries[0] for encap, _ in lists}
    return {start for start in starts if _can_leave(view, start)}


def _can_leave(view: DeviceView, start: int) -> bool:
    """Whether the list's first entry has a usable port on this device."""
    fib = view.fib(6)
    entry = fib.lookup(start) if fib is not None else None
    if fib is None or entry is None:
        return False
    if entry.action == SRV6_LOCAL:
        if entry.sid.behavior != END_X:
            return True  # later segments decide
        ports = {entry.sid.interface}
    else:
        group = fib.group(entry)
        ports = {a.interface for a in group.adjacencies} if group is not None else set()
    return any(
        (node := view.interface(port)) is not None and _l3_usable(node, 6)
        for port in ports
    )


def _bind_adjacency(view: DeviceView, adj: Adjacency) -> Adjacency:
    if adj.nexthop is not None:
        mac = view.neighbor_mac(adj.interface, 6, adj.nexthop)
    else:
        mac = view.peer_mac(adj.interface)
    return dataclasses.replace(adj, mac=mac)


def _l3_usable(node: Any, af: int) -> bool:
    from netlab_sim._model.interfaces import l3_usable

    return l3_usable(node, af)


def live_legs(
    view: DeviceView, group: NexthopGroup, af: int
) -> tuple[tuple[Adjacency, ...], tuple[int, ...]]:
    """Withdraw hard drains, then apply any local repair at detection."""
    legs = tuple(
        (a, w)
        for a, w in zip(group.adjacencies, group.weights, strict=True)
        if not view.excluded_egress(a.interface)
    )
    if not view.local_repair():
        if len(legs) == len(group.adjacencies):
            return group.adjacencies, group.weights
        return tuple(a for a, _ in legs), tuple(w for _, w in legs)
    live = [
        (a, w)
        for a, w in legs
        if (node := view.interface(a.interface)) is not None and _l3_usable(node, af)
    ]
    if not live and len(legs) == len(group.adjacencies):
        return group.adjacencies, group.weights
    keep = live or legs
    return tuple(a for a, _ in keep), tuple(w for _, w in keep)


def tie_order(view: DeviceView, legs: tuple[Adjacency, ...]) -> list[int]:
    """Indices of *legs* in the order in which equal shares take whole units.

    The router whose name sorts first leads. Port names decide only between
    parallel links. A bundle stands at the far end of its first linked member.
    """

    def key(index: int) -> tuple[str, str, int]:
        from netlab_sim._model.interfaces import PortChannelNode

        name = legs[index].interface
        node = view.interface(name)
        members = (
            sorted(node.oper.members) if isinstance(node, PortChannelNode) else [name]
        )
        for member in members:
            if (tx := view.link_for(member)) is not None:
                return tx[1][0], name, index
        return name, name, index

    return [i for _, _, i in ordered_hops(key(i) for i in range(len(legs)))]


def forward_ip(
    view: DeviceView,
    packet: IPPacket,
    ingress: str | None,
    stage: int,
    *,
    encap: Srv6Encap | None = None,
    policy: PolicyRef | None = None,
    select: Selection | None = None,
    fluid: bool = False,
    policies: list[tuple[int, int]] | None = None,
) -> StepResult:
    """Execute the action program, shared by trace and Simulation.send.

    ``encap`` supplies an uncompiled ENCAP action (also useful to steering).
    Compiled FIB legs retain the same Srv6Encap and execute its transformations
    before selecting a resolved leg using the resulting outer flow key.
    """
    if (blocked := view.blocked()) is not None:
        return StepResult(DROP, blocked)
    compiled: NexthopGroup | None = None
    sr = stage in (AFTER_ENCAP, AFTER_DECAP) or (
        isinstance(packet, IPv6Packet)
        and (
            packet.srh is not None
            or isinstance(packet.payload, (IPv4Packet, IPv6Packet))
        )
    )
    do_steer = stage in (ORIGINATED, TRANSIT, AFTER_DECAP)
    nested = False
    # Bounds same-device ENCAP -> DECAP -> ENCAP cycles independently of TTL.
    for _ in range(256):
        if do_steer:
            if encap is None:
                if policies is not None:
                    ref = policy or steering_policy(view, packet)
                    if ref is not None:
                        policies.append((ref.color, ref.endpoint))
                action = steer(view, packet, policy=policy, select=select)
                policy = None  # Demand override is consumed at the initial ingress.
                if isinstance(action, str):
                    return StepResult(DROP, action)
                encap = action
            do_steer = False
        if encap is not None:
            if policies is not None and encap.policy is not None:
                policies.append(encap.policy)
            sr = True
            try:
                source = (
                    encap.source if encap.source is not None else view.srv6_source()
                )
                if source is None:
                    return StepResult(DROP, NO_SOURCE)
                packet = encapsulate(
                    packet,
                    encap.entries,
                    behavior=encap.behavior,
                    source=source,
                    hop_limit=view.srv6_hop_limit(),
                    flow_label=flow_label_for(FlowKey.from_packet(packet)),
                    transit=stage == TRANSIT and not fluid,
                    nested=nested,
                )
            except ValueError as error:
                return StepResult(DROP, str(error))
            stage = AFTER_ENCAP
            encap, nested = None, False
        af = 4 if isinstance(packet, IPv4Packet) else 6
        fib = view.fib(af)
        entry = fib.lookup(packet.dst) if fib is not None else None
        if entry is None:
            return StepResult(DROP, NO_ROUTE)
        if entry.action == RECEIVE:
            # RFC 8754 section 4.3.2: an ordinary local interface cannot consume
            # an active segment. Only a valid chain with SL=0 can be delivered.
            if isinstance(packet, IPv6Packet) and (
                validate_chain(packet) is not None
                or (packet.srh is not None and packet.srh.segments_left != 0)
            ):
                return StepResult(DROP, SRH_MALFORMED)
            return StepResult(DELIVER, packet=packet)
        if entry.action in DROP_ACTIONS:
            reason = (
                POLICY_DOWN
                if isinstance(entry.program, PolicyRef)
                else ACTION_DROP_REASON[entry.action]
            )
            if policies is not None and isinstance(entry.program, PolicyRef):
                policies.append((entry.program.color, entry.program.endpoint))
            if entry.action == DROP_UNREACHABLE and any(
                row[2].name == 'srv6-local' for row in entry.contributing
            ):
                reason = SID_UNKNOWN
            return StepResult(DROP, reason)
        if entry.action == SRV6_LOCAL:
            sr = True
            if fluid and isinstance(packet, IPv6Packet):
                packet = dataclasses.replace(packet, hop_limit=255)
            result = local_sid(packet, entry.sid)
            if result.action in (DROP, DELIVER):
                return StepResult(result.action, result.reason, packet=result.packet)
            assert result.packet is not None
            packet = result.packet
            if result.action == CROSS_CONNECT:
                assert result.adjacency is not None
                return _transmit(
                    view,
                    packet,
                    _bind_adjacency(view, result.adjacency),
                    sr=True,
                    select=select,
                    name_link=entry.sid.persistent,
                )
            if result.action == DECAP_LOOKUP:
                stage, compiled, do_steer = AFTER_DECAP, None, True
            elif result.action == POLICY_ENCAP:
                lists = binding_lists(fib, entry.sid)
                if not lists:
                    return StepResult(DROP, POLICY_DOWN)
                action = _select_list(view, packet, lists, select, whole=True)
                encap, nested, stage, compiled = action, True, AFTER_ENCAP, None
            else:
                stage = AFTER_ENCAP  # local behavior already paid its hop-limit cost
            continue
        group = compiled if compiled is not None else fib.group(entry) if fib else None
        if group is None or not group.adjacencies:
            return StepResult(DROP, NO_ROUTE)
        if compiled is None and any(a.encap is not None for a in group.adjacencies):
            # Select a transformation on the inner key before underlay ECMP
            # uses the outer key. Sum resolved shares for each distinct list.
            choices = tuple(dict.fromkeys(a.encap for a in group.adjacencies))
            lists = tuple(
                (choice, sum(a.weight for a in group.adjacencies if a.encap == choice))
                for choice in choices
            )
            if all(isinstance(choice, Srv6Encap) for choice in choices):
                chosen = _select_list(view, packet, lists, select)
            else:
                weights = tuple(weight for _, weight in lists)
                chosen = choices[_select(view, 'policy', packet, weights, select)]
            if isinstance(chosen, PolicyByClass):
                ref = chosen.policy(packet.dscp)
                if ref is None:
                    return StepResult(DROP, POLICY_DOWN)
                if policies is not None:
                    policies.append((ref.color, ref.endpoint))
                action = steer(view, packet, policy=ref, select=select)
                if not isinstance(action, Srv6Encap):
                    return StepResult(DROP, POLICY_DOWN)
                encap = action
                continue
            legs = tuple(a for a in group.adjacencies if a.encap == chosen)
            group = NexthopGroup(group.id, legs)
            if chosen is not None:
                if not isinstance(chosen, Srv6Encap):
                    return StepResult(DROP, SRV6_UNSUPPORTED)
                encap, compiled = chosen, group
                continue
        # RFC 1812 section 4.2.2.9: transit only, never after local SID or decap.
        if stage == TRANSIT and not fluid:
            ttl = packet.ttl if isinstance(packet, IPv4Packet) else packet.hop_limit
            if ttl <= 1:
                return StepResult(DROP, TTL_EXPIRED)
            packet = (
                dataclasses.replace(packet, ttl=ttl - 1)
                if isinstance(packet, IPv4Packet)
                else dataclasses.replace(packet, hop_limit=ttl - 1)
            )
        legs, weights = live_legs(view, group, af)
        if not legs:
            return StepResult(DROP, HARD_DRAIN)
        if not any(weights):
            return StepResult(DROP, NO_ROUTE)
        if fluid and len(legs) > 1:
            order = tie_order(view, legs)
            legs = tuple(legs[i] for i in order)
            weights = tuple(weights[i] for i in order)
        adj = legs[_select(view, 'ecmp', packet, weights, select)]
        return _transmit(
            view,
            packet,
            adj,
            connected=entry if entry.connected else None,
            sr=sr,
            select=select,
            name_link=fluid,
        )
    return StepResult(DROP, LOOP)


def _transmit(
    view: DeviceView,
    packet: IPPacket,
    adj: Adjacency,
    *,
    connected: FibEntry | None = None,
    sr: bool = False,
    select: Selection | None = None,
    name_link: bool = False,
) -> StepResult:
    """Shared egress checks; a CROSS_CONNECT enters here without a DA lookup.

    With ``name_link`` a loss on a port that is down names the link and not just
    the device: traffic volumes are counted per link, and a persistent SID keeps
    sending to that port.
    """
    from netlab_sim._model.interfaces import OperState, PortChannelNode

    af = 4 if isinstance(packet, IPv4Packet) else 6
    if view.excluded_egress(adj.interface):
        return StepResult(DROP, HARD_DRAIN, egress=adj.interface)
    egress = view.interface(adj.interface)
    if egress is None or not _l3_usable(egress, af):
        down = StepResult(DROP, EGRESS_DOWN, egress=adj.interface)
        if name_link and (tx := view.link_for(adj.interface)) is not None:
            link, peer = tx
            edge = link.edge_id((view.name, adj.interface))
            return dataclasses.replace(
                down, link_id=link.id, edge_id=edge, peer=peer, packet=packet
            )
        return down
    if adj.mac is None:
        return StepResult(DROP, ADJ_UNRESOLVED, egress=adj.interface)
    # Plain IP checks MTU before LAG membership when choosing the drop reason.
    if not sr and ip_size(packet) > egress.config.mtu:
        return StepResult(DROP, MTU_EXCEEDED, egress=adj.interface)
    member = adj.interface
    if isinstance(egress, PortChannelNode):
        members = view.active_members(adj.interface)
        if not members:
            return StepResult(DROP, EGRESS_DOWN, egress=adj.interface)
        member = members[_select(view, 'lag', packet, (1,) * len(members), select)]
    if sr and ip_size(packet) > egress.config.mtu:
        return StepResult(DROP, MTU_EXCEEDED, egress=adj.interface)
    tx = view.link_for(member)
    if tx is None:
        return StepResult(DROP, EGRESS_DOWN, egress=adj.interface, member=member)
    link, peer = tx
    if connected is not None and not (
        connected.connected_unicast(af, packet.dst)
        and view.peer_owns_address(peer, af, packet.dst)
    ):
        return StepResult(DROP, ADJ_UNRESOLVED, egress=adj.interface)
    member_node = view.interface(member)
    rx_admin, rx_enabled = view.endpoint_usable(peer)
    from netlab_sim._model.interfaces import AdminState
    from netlab_sim._model.links import transfer_blocked

    blocked = transfer_blocked(
        link.oper.state,
        member_node.config.admin == AdminState.UP,
        view.enabled(),
        rx_admin,
        rx_enabled,
    )
    if blocked is None and link.config.dropped & (
        1 << link.direction((view.name, member))
    ):
        blocked = ELEMENT_DROP
    if blocked is not None:
        return StepResult(
            DROP,
            blocked,
            egress=adj.interface,
            member=member,
            link_id=link.id,
            edge_id=link.edge_id((view.name, member)),
            peer=peer,
            packet=packet,
        )
    if member_node.oper.oper != OperState.UP:
        return StepResult(DROP, EGRESS_DOWN, egress=adj.interface, member=member)
    return StepResult(
        TRANSMIT,
        egress=adj.interface,
        member=member if member != adj.interface else None,
        link_id=link.id,
        edge_id=link.edge_id((view.name, member)),
        peer=peer,
        packet=packet,
        mac_dst=adj.mac,
        mac_src=egress.mac,
    )


def receive_frame(
    view: DeviceView,
    ingress: str,
    frame: EthernetFrame,
    *,
    policies: list[tuple[int, int]] | None = None,
) -> StepResult:
    """L2 checks, then the IP step as a transit packet."""
    from netlab_sim._model.interfaces import EthernetNode, OperState

    node = view.interface(ingress)
    if node is None or node.oper.oper != OperState.UP:
        return StepResult(DROP, IFACE_DOWN)
    logical = node
    if isinstance(node, EthernetNode) and node.config.aggregate_id is not None:
        logical = view.interface(node.config.aggregate_id)
    if frame.vlan is not None:
        return StepResult(DROP, VLAN_UNSUPPORTED)
    if frame.dst != logical.mac and not ((frame.dst >> 40) & 1):
        return StepResult(DROP, MAC_MISMATCH)
    if frame.ethertype not in (ETHERTYPE_IPV4, ETHERTYPE_IPV6) or not isinstance(
        frame.payload, (IPv4Packet, IPv6Packet)
    ):
        return StepResult(DROP, UNSUPPORTED_ETHERTYPE)
    return forward_ip(view, frame.payload, ingress, TRANSIT, policies=policies)


@record
class Hop:
    device: str
    ingress: str | None
    egress: str | None
    member: str | None
    link_id: str | None
    edge_id: int | None
    packet: Any
    outcome: str
    reason: str | None


@record
class Trace:
    hops: tuple[Hop, ...]
    outcome: str
    reason: str | None

    @property
    def path(self) -> tuple[str, ...]:
        return tuple(h.device for h in self.hops)


class Revisit:
    """Whether a walk is back in a state that it has already been in.

    Its own hop limit ends a packet in an ordinary loop. Devices that take a
    header off and put a fresh one on can pass a packet round unchanged for ever.
    One state is kept and replaced after 1, 2, 4... steps, so a cycle of any
    length is met without a record of the whole walk.
    """

    def __init__(self) -> None:
        self.kept: Any = None
        self.left = self.span = 1

    def __call__(self, state: tuple[Any, ...]) -> bool:
        if state == self.kept:
            return True
        self.left -= 1
        if not self.left:
            self.kept = state
            self.span *= 2
            self.left = self.span
        return False


def trace(views: Callable[[str], DeviceView], device: str, packet: IPPacket) -> Trace:
    """Walk a packet from *device* (originated) until delivered or dropped."""
    hops: list[Hop] = []
    current = device
    ingress: str | None = None
    frame: EthernetFrame | None = None
    revisit = Revisit()
    while not revisit((current, ingress, packet)):
        view = views(current)
        if frame is None:
            result = forward_ip(view, packet, None, ORIGINATED)
        else:
            assert ingress is not None
            result = receive_frame(view, ingress, frame)
        hops.append(
            Hop(
                current,
                ingress,
                result.egress,
                result.member,
                result.link_id,
                result.edge_id,
                result.packet,
                result.outcome,
                result.reason,
            )
        )
        if result.outcome != TRANSMIT:
            return Trace(tuple(hops), result.outcome, result.reason)
        assert result.peer is not None and result.packet is not None
        packet = result.packet
        ethertype = ETHERTYPE_IPV4 if isinstance(packet, IPv4Packet) else ETHERTYPE_IPV6
        frame = EthernetFrame(
            result.mac_dst or 0, result.mac_src or 0, ethertype, packet
        )
        current, ingress = result.peer
    return Trace(tuple(hops), DROP, LOOP)


import dataclasses  # noqa: E402
from typing import Callable  # noqa: E402
