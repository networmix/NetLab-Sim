"""Flow placement: demands become per-edge offered, carried and dropped
rates by walking each forwarding-equivalence class over the FIBs.

FLUID demands with identical forwarding (same family, destination, DSCP
and packet template) share one class walk: destination-based forwarding
is linear in inflow, so a class is walked once with all its sources and
each demand's result is its rate times the class fractions. HASH demands
execute the forward step per microflow. In cyclic forwarding a share
keeps its own visited states and is lost after crossing the direction
that closes its loop. Physical failures (``LINK_DOWN`` / ``RX_DOWN``) and MTU are
checked per edge, so stale routing during debounce shows as drops.
"""

from __future__ import annotations

import dataclasses
import heapq
import math
from collections import defaultdict
from dataclasses import field
from fractions import Fraction
from functools import partial
from itertools import groupby
from typing import Any, Iterator, Literal, NamedTuple, Protocol, TypeVar

from netlab_sim._model import derive
from netlab_sim._model import forwarding as fw
from netlab_sim._model.addressing import AddressFamily, to_int
from netlab_sim._model.contracts import STATIC
from netlab_sim._model.domains import FlowEndpoints
from netlab_sim._model.hashing import BalancerKind
from netlab_sim._model.interfaces import (
    AdminState,
    OperState,
    PortChannelNode,
    l3_usable,
)
from netlab_sim._model.links import transfer_blocked
from netlab_sim._model.packets import (
    AFTER_DECAP,
    AFTER_ENCAP,
    ETHERNET_HEADER,
    ETHERTYPE_IPV4,
    ETHERTYPE_IPV6,
    IPV4_HEADER,
    IPV6_HEADER,
    ORIGINATED,
    SRH,
    SRH_BASE,
    SRH_ENTRY,
    TRANSIT,
    EthernetFrame,
    IPv4Packet,
    IPv6Packet,
    L4Header,
    PacketTemplate,
    frame_size,
    ip_size,
)
from netlab_sim._model.routing import RECEIVE_NH
from netlab_sim._model.srv6 import NESTED_ENCAP_UNSUPPORTED, PolicyRef
from netlab_sim._model.state import (
    FloatArray,
    NetworkState,
    PMap,
    diff_pmap,
    empty_pmap,
    record,
)

FLUID = 1
HASH = 2

Admission = Literal['none', 'controlled']


class ControlledAdmissionBinds(ValueError):
    """The native lane cannot preserve the offered injection at this edge."""

    def __init__(self, edge: int, link: str, priority: int, claims: list[str]) -> None:
        self.edge, self.link, self.priority = edge, link, priority
        self.claims = tuple(claims)
        super().__init__(
            f'controlled admission binds on {link!r}, priority {priority}, demands {claims!r}'
        )


class SharingDidNotSettle(ValueError):
    """The placement could not establish a stable whole-unit allocation."""

    def __init__(
        self, priority: int, claims: tuple[str, ...], links: tuple[str, ...]
    ) -> None:
        self.priority, self.claims, self.links = priority, claims, links
        super().__init__(f'loss iteration did not settle at priority {priority}')


class AmbiguousLoopShares(ValueError):
    """The aggregate split does not determine which arriving units revisit a router."""

    def __init__(self, router: str, demand: str | None) -> None:
        self.router, self.demand = router, demand
        super().__init__(
            f'ambiguous loop shares at group {router!r}, demand {demand!r}'
        )


@record
class Demand:
    id: str
    source: str
    dst: int
    af: int
    rate: float | Fraction
    """IP-payload bit/s, kept exact until it is counted in units."""
    template: PacketTemplate | None = None
    payload_size: int = 1000
    mode: int = FLUID
    dscp: int = 0
    flows: int = 1
    priority: int = 0
    tag: str | None = None
    steer: PolicyRef | None = None
    claim: str | None = field(default=None, repr=False)
    """Keep injections from multiple sources under one contention claim."""

    def __post_init__(self) -> None:
        where = f'demand {self.id!r}'
        _check_rate(where, self.rate)
        if type(self.mode) is not int or self.mode not in (FLUID, HASH):
            raise ValueError(f'{where}: mode must be FLUID or HASH, got {self.mode!r}')
        if type(self.flows) is not int or self.flows < 1:
            raise ValueError(f'{where}: flows must be a whole number >= 1')
        if self.template is None and self.payload_size <= 0:
            raise ValueError(f'{where}: payload_size must be > 0')
        if self.template is not None and inner_payload_size(self.template) <= 0:
            raise ValueError(f'{where}: template needs payload_size > 0')

    @property
    def class_key(self) -> tuple:
        base = (self.af, self.dst, self.dscp, self.payload_size)
        if self.template is None and self.steer is None:
            return base  # Plain-IP keys keep their original shape.
        template = _ordered_value(self.template) if self.template is not None else ()
        steer = (
            (self.steer.color, self.steer.endpoint) if self.steer is not None else ()
        )
        return (*base, template, steer)

    @property
    def endpoints(self) -> FlowEndpoints:
        target = self.template or self
        return self.source, target.af, target.dst


def inner_payload_size(template: PacketTemplate) -> int:
    """One authoritative rate denominator: payload of the innermost IP header."""
    while template.inner is not None:
        template = template.inner
    return template.payload_size


def _ordered_value(value: Any) -> tuple:
    """Explicit tags keep optional headers/records totally ordered, deterministically."""
    if value is None:
        return (0,)
    if isinstance(value, int):
        return (1, value)
    if isinstance(value, tuple):
        return (2, tuple(_ordered_value(item) for item in value))
    if isinstance(value, (PacketTemplate, SRH)):
        return (
            3 if isinstance(value, PacketTemplate) else 4,
            tuple(
                _ordered_value(getattr(value, f.name))
                for f in dataclasses.fields(value)
            ),
        )
    raise TypeError(f'unsupported packet-template field: {type(value).__name__}')


def _check_rate(where: str, rate: object) -> None:
    if (
        isinstance(rate, bool)
        or not isinstance(rate, (int, float, Fraction))
        or not 0 <= rate < math.inf
    ):
        raise ValueError(f'{where}: rate must be a finite number >= 0, got {rate!r}')


def make_demand(
    id: str, source: str, dst: str, rate: float | Fraction, **kw: Any
) -> Demand:
    _check_rate(f'demand {id!r}', rate)
    dst_int, af = to_int(dst)
    return Demand(id, source, dst_int, af, rate, **kw)


@record
class SourceResult:
    """One source's exact share of a class walk, as fractions of that
    source's unit rate."""

    edges: tuple[tuple[int, Fraction], ...]
    carried: tuple[tuple[int, Fraction], ...]
    delivered: Fraction
    drops: tuple[tuple[str, str, Fraction], ...]
    transmissions: tuple[_Transmission, ...] = field(default=(), repr=False)
    policy_outcomes: tuple[tuple[str, int, int, str, str, Fraction], ...] = field(
        default=(), repr=False
    )
    """Internal accounting metadata; omitted from the stable plain-IP repr."""


@record
class ClassResult:
    """Unit result of one class walk: fractions of a unit payload rate."""

    edges: tuple[tuple[int, Fraction], ...]
    """``(edge_id, fraction of the class inflow attempted on the edge)`` per source-weighted unit."""
    carried: tuple[tuple[int, Fraction], ...]
    delivered: Fraction
    drops: tuple[tuple[str, str, Fraction], ...]
    """``(reason, device or edge id, fraction)``."""
    visited: tuple[str, ...]
    """Devices consulted by the walk; validity is checked against the report's dependency table."""
    sources: tuple[tuple[str, Fraction], ...] = ()
    per_source: tuple[tuple[str, SourceResult], ...] = ()
    """Exact per-source results, filled only when the class has several
    sources and loses traffic (otherwise every source is fully delivered)."""
    transmissions: tuple[_Transmission, ...] = field(default=(), repr=False)
    policy_outcomes: tuple[tuple[str, int, int, str, str, Fraction], ...] = field(
        default=(), repr=False
    )
    """Each leg's attempted/carried payload fraction and transmitted frame bytes.
    Packet rate on a leg is ``fraction * payload_rate / (8 * payload_size)``.
    Repeated uses of a physical edge remain separate transmissions."""
    cacheable: bool = field(default=True, repr=False)
    """False for injected steps whose external inputs have no dependency token."""


@record
class PolicyDelivery:
    device: str
    color: int
    endpoint: int
    delivered: float
    drops: tuple[tuple[str, str, float], ...] = ()


@record
class DemandResult:
    demand: str
    delivered: float
    """Payload bit/s delivered."""
    drops: tuple[tuple[str, str, float], ...]
    edges: tuple[tuple[int, float], ...] = ()
    """``(edge_id, payload bit/s attempted)`` in FULL detail."""
    policies: tuple[PolicyDelivery, ...] = field(default=(), repr=False)
    offered: float = field(default=0.0, repr=False)
    excused: float = field(default=0.0, repr=False)

    @property
    def lost(self) -> float:
        """Sum of recorded path and capacity losses, excluding excused traffic."""
        return math.fsum(rate for _, _, rate in self.drops)


@record
class PlacementReport:
    version: int
    admission: Admission
    q: Fraction
    edge_count: int
    offered: FloatArray
    """Payload bit/s attempted per directed edge (``2*link.index + direction``)."""
    carried: FloatArray
    """Payload bit/s carried per directed edge."""
    dropped: FloatArray
    """Payload bit/s dropped on the edge (physical, MTU, loop, congestion)."""
    capacity: FloatArray
    """Capacity in payload bit/s per directed edge."""
    wire_offered: FloatArray
    """Attempted bit/s with each transmission's frame overhead."""
    wire_carried: FloatArray
    """Carried bit/s with each transmission's frame overhead."""
    edge_links: PMap[int, str] = field(default_factory=empty_pmap)
    demands: PMap[str, DemandResult] = field(default_factory=empty_pmap)
    classes: PMap[tuple, ClassResult] = field(default_factory=empty_pmap)
    deps: PMap[str, DepToken] = field(default_factory=empty_pmap)
    """Per-device dependency tokens the cached classes were computed against."""
    delivered_total: float = 0.0
    dropped_by_reason: PMap[str, float] = field(default_factory=empty_pmap)

    # -- views ----------------------------------------------------------------

    def utilization(self, edge_id: int) -> float:
        return _direction_utilization(self.carried[edge_id], self.capacity[edge_id])

    def oversubscribed(self) -> list[tuple[int, float]]:
        out = [
            (e, self.utilization(e))
            for e in range(self.edge_count)
            if self.capacity[e] > 0 and self.offered[e] > self.capacity[e]
        ]
        return sorted(out, key=lambda x: (-x[1], x[0]))

    def oversubscribed_count(self) -> int:
        cap, off = self.capacity.view(), self.offered.view()
        return sum(1 for e in range(self.edge_count) if cap[e] > 0 and off[e] > cap[e])

    def max_utilization(self) -> float:
        return max(
            (
                self.utilization(e)
                for e in range(self.edge_count)
                if self.capacity[e] > 0
            ),
            default=0.0,
        )


# ---------------------------------------------------------------------------
# Edge index
# ---------------------------------------------------------------------------


def _direction_utilization(carried: float, capacity: float) -> float:
    if capacity > 0:
        return carried / capacity
    if carried != 0:
        raise ValueError(f'nonzero carried rate at zero capacity: {carried!r}')
    if capacity != 0:
        raise ValueError(f'invalid effective capacity: {capacity!r}')
    return 0.0


def _edge_tables(
    state: NetworkState,
) -> tuple[int, dict[int, str], list[float | Fraction]]:
    n = 0
    links: dict[int, str] = {}
    caps: list[float | Fraction] = []
    for link in state.links.values():
        n = max(n, 2 * link.index + 2)
    caps = [0.0] * n
    for lid, link in state.links.items():
        a = state.devices[link.a[0]]
        b = state.devices[link.b[0]]
        a_up = a.interfaces[link.a[1]].config.admin == AdminState.UP
        b_up = b.interfaces[link.b[1]].config.admin == AdminState.UP
        cap = (
            0.0
            if transfer_blocked(
                link.oper.state, a_up, a.config.enabled, b_up, b.config.enabled
            )
            else derive.link_capacity(state, link)
        )
        for d in (0, 1):
            links[2 * link.index + d] = lid
            caps[2 * link.index + d] = cap
    return n, links, caps


def _frame_size(af: int, payload_size: int) -> int:
    return (
        ETHERNET_HEADER
        + (IPV4_HEADER if af == AddressFamily.IPV4 else IPV6_HEADER)
        + payload_size
    )


# ---------------------------------------------------------------------------
# Class walk (FLUID)
# ---------------------------------------------------------------------------


class _PacketState(NamedTuple):
    """Forwarding identity, excluding TTL (FLUID tracks repeated forwarding states).

    Production vertices retain the same normalized forwarding header token,
    including plain IP. Source addresses and flow labels do not distinguish
    FLUID's ideal weighted choices. Abbreviated states support injected steps.
    SR steps must retain the complete remaining SID/action continuation, not
    just the active DA: equal-sized SRHs can have different tails. ``stage``
    distinguishes an unconsumed demand override from subsequent ingress;
    without that override ORIGINATED and TRANSIT are equivalent in FLUID.
    Tuple ordering makes vertex and leg ordering stable without hash/id order.
    """

    inner_af: int
    outer: bool = False
    srh_entries: int = 0
    active_da: int = 0
    continuation: tuple[int, ...] = ()
    stage: int = ORIGINATED
    policies: tuple[tuple[str, int, int], ...] = ()
    wire: tuple = ()

    def encap(
        self, active_da: int, srh_entries: int = 0, continuation: tuple[int, ...] = ()
    ) -> _PacketState:
        """Push the outer IPv6 header stack; the SR step supplies its continuation."""
        if self.outer:
            raise ValueError(NESTED_ENCAP_UNSUPPORTED)
        if srh_entries < 0:
            raise ValueError('SRH entry count must be non-negative')
        return _PacketState(
            self.inner_af,
            True,
            srh_entries,
            active_da,
            continuation,
            AFTER_ENCAP,
            self.policies,
        )

    def decap(self) -> _PacketState:
        """Pop the outer stack and expose the inner steering context."""
        return (
            _PacketState(self.inner_af, stage=AFTER_DECAP, policies=self.policies)
            if self.outer
            else self
        )

    def frame_size(self, payload_size: int) -> int:
        # RFC 8200 section 3 and RFC 8754 section 2: outer 40 + SRH 8 + 16*n.
        if self.wire:
            if not self.outer and (
                self.inner_af == AddressFamily.IPV4 or not self.wire[7]
            ):
                return _frame_size(self.inner_af, self.wire[6])
            return frame_size(_packet_from_token(self.wire))
        size = _frame_size(self.inner_af, payload_size)
        if self.outer:
            size += IPV6_HEADER
            if self.srh_entries:
                size += SRH_BASE + SRH_ENTRY * self.srh_entries
        return size


_Vertex = tuple[str, _PacketState]


_Entry = tuple[_Vertex, int]
"""One of a claim's ways onto an edge: a router's leg for one packet state."""

_Limits = dict[int, dict[_Entry | None, int]]
"""The units that may pass on binding edges, by entry. None stands for the
entries without a limit of their own, which take what is left in walk order."""


class _Transmission(NamedTuple):
    edge_id: int
    frame_size: int
    offered: Fraction
    carried: Fraction
    entry: _Entry | None = None
    """None if the leg cannot be used at all."""


@record
class _Edge:
    edge_id: int
    peer: str
    fraction: Fraction
    blocked: str | None
    """Physical or MTU reason, or ``None``."""
    frame_size: int
    packet_state: _PacketState
    """Successor state after this transmission's complete local action program."""

    branch: tuple[int, ...] = ()


class _Terminal(NamedTuple):
    reason: str
    fraction: Fraction
    history: tuple[tuple[str, int, int], ...] = ()
    branch: tuple[int, ...] = ()


_Decision = tuple[str, Any, list[_Edge], list[_Terminal]]


class _Step(Protocol):
    def __call__(
        self,
        state: NetworkState,
        device: str,
        packet_state: _PacketState,
        af: int,
        dst: int,
        payload_size: int,
        *,
        template: PacketTemplate | None,
        steer: PolicyRef | None,
        dscp: int,
    ) -> _Decision:
        """Expand local actions into ordered physical legs and node drops.

        ENCAP/DECAP steps transform the state before egress resolution, using
        ``encap``/``decap`` and then ``_egress_edges`` (or a cross-connect).
        Each returned edge carries the transmitted size and successor state.
        The step owns local-action validation and steering consumption; the
        walk owns SCCs, physical-leg accounting and capacity allocation.
        """
        ...


def _egress_edges(
    state: NetworkState,
    device: str,
    packet_state: _PacketState,
    af: int,
    dst: int,
    payload_size: int,
    *,
    template: PacketTemplate | None = None,
    steer: PolicyRef | None = None,
    dscp: int = 0,
    view: Any = None,
) -> _Decision:
    """FIB decision at *device* for *dst*: ``(action, entry, edges, node_drops)``."""
    from netlab_sim._model.network import _View

    if view is None:
        view = _View(state, device)
    if (blocked := view.blocked()) is not None:
        return (
            fw.DROP,
            None,
            [],
            [_Terminal(blocked, Fraction(1), packet_state.policies)],
        )
    if steer is not None and packet_state.stage == ORIGINATED:
        return (
            fw.DROP,
            None,
            [],
            [_Terminal(fw.SRV6_UNSUPPORTED, Fraction(1), packet_state.policies)],
        )
    if packet_state.outer:
        af, dst = AddressFamily.IPV6, packet_state.active_da
    frame_len = packet_state.frame_size(payload_size)
    ip_len = frame_len - ETHERNET_HEADER
    dev = state.devices[device]
    fib = view.fib(af)
    entry = fib.lookup(dst) if fib is not None else None
    if entry is None:
        return (
            fw.DROP,
            None,
            [],
            [_Terminal(fw.NO_ROUTE, Fraction(1), packet_state.policies)],
        )
    if entry.action == fw.RECEIVE:
        return fw.DELIVER, entry, [], []
    if entry.action in fw.DROP_ACTIONS:
        return (
            fw.DROP,
            entry,
            [],
            [
                _Terminal(
                    fw.ACTION_DROP_REASON[entry.action],
                    Fraction(1),
                    packet_state.policies,
                )
            ],
        )
    if entry.action != fw.FORWARD:
        return (
            fw.DROP,
            entry,
            [],
            [_Terminal(fw.SRV6_UNSUPPORTED, Fraction(1), packet_state.policies)],
        )
    group = fib.group(entry) if fib is not None else None
    if group is None or not group.adjacencies:
        return (
            fw.DROP,
            entry,
            [],
            [_Terminal(fw.NO_ROUTE, Fraction(1), packet_state.policies)],
        )
    edges: list[_Edge] = []
    drops: list[_Terminal] = []
    legs, weights = fw.live_legs(view, group, af)
    if not legs:
        return (
            fw.DROP,
            entry,
            [],
            [_Terminal(fw.HARD_DRAIN, Fraction(1), packet_state.policies)],
        )
    total = sum(weights)
    if not total:
        return (
            fw.DROP,
            entry,
            [],
            [_Terminal(fw.NO_ROUTE, Fraction(1), packet_state.policies)],
        )

    def next_address(index: int) -> tuple[str, str, int]:
        adj = legs[index]
        port = dev.interfaces.get(adj.interface)
        members = (
            sorted(port.oper.members)
            if isinstance(port, PortChannelNode)
            else [adj.interface]
        )
        for member in members:
            link = derive.link_of(state, device, member)
            if link is not None:
                return link.other((device, member))[0], adj.interface, index
        return adj.interface, adj.interface, index

    rank = {
        i: rank for rank, i in enumerate(sorted(range(len(legs)), key=next_address))
    }
    for i, (adj, weight) in enumerate(zip(legs, weights, strict=True)):
        if not weight:
            continue
        branch = (rank[i],)
        share = Fraction(weight, total)
        egress = dev.interfaces.get(adj.interface)
        if egress is None or not l3_usable(egress, af):
            link = derive.link_of(state, device, adj.interface)
            # Keep each failed physical leg visible to the integrality check.
            if link is None:
                drops.append(
                    _Terminal(fw.EGRESS_DOWN, share, packet_state.policies, branch)
                )
            else:
                edges.append(
                    _Edge(
                        link.edge_id((device, adj.interface)),
                        link.other((device, adj.interface))[0],
                        share,
                        fw.EGRESS_DOWN,
                        frame_len,
                        packet_state,
                        branch,
                    )
                )
            continue
        if adj.mac is None:
            drops.append(
                _Terminal(fw.ADJ_UNRESOLVED, share, packet_state.policies, branch)
            )
            continue
        if ip_len > egress.config.mtu:
            drops.append(
                _Terminal(fw.MTU_EXCEEDED, share, packet_state.policies, branch)
            )
            continue
        if isinstance(egress, PortChannelNode):
            members = view.active_members(adj.interface)
            if not members:
                drops.append(
                    _Terminal(fw.EGRESS_DOWN, share, packet_state.policies, branch)
                )
                continue
            member_share = share / len(members)
        else:
            members = [adj.interface]
            member_share = share
        for j, member in enumerate(members):
            choice = (*branch, j)
            link = derive.link_of(state, device, member)
            mnode = dev.interfaces[member]
            if link is None:
                drops.append(
                    _Terminal(
                        fw.EGRESS_DOWN, member_share, packet_state.policies, choice
                    )
                )
                continue
            peer = link.other((device, member))
            if entry.connected and not (
                entry.connected_unicast(af, dst)
                and derive.peer_owns_address(state, peer, af, dst)
            ):
                drops.append(
                    _Terminal(
                        fw.ADJ_UNRESOLVED, member_share, packet_state.policies, choice
                    )
                )
                continue
            pdev = state.devices.get(peer[0])
            pnode = pdev.interfaces.get(peer[1]) if pdev is not None else None
            blocked = transfer_blocked(
                link.oper.state,
                mnode.config.admin == AdminState.UP,
                dev.config.enabled,
                pnode is not None and pnode.config.admin == AdminState.UP,
                pdev is not None and pdev.config.enabled,
            )
            if blocked is None and link.config.dropped & (
                1 << link.direction((device, member))
            ):
                blocked = fw.ELEMENT_DROP
            if blocked is None and mnode.oper.oper != OperState.UP:
                blocked = fw.EGRESS_DOWN
            edges.append(
                _Edge(
                    link.edge_id((device, member)),
                    peer[0],
                    member_share,
                    blocked,
                    frame_len,
                    packet_state,
                    choice,
                )
            )
    return fw.TRANSMIT, entry, edges, drops


class _Branch(Exception):
    def __init__(self, weights: tuple[int, ...]) -> None:
        self.weights = weights


def _forward_edges(
    state: NetworkState,
    device: str,
    packet_state: _PacketState,
    af: int,
    dst: int,
    payload_size: int,
    *,
    template: PacketTemplate | None = None,
    steer: PolicyRef | None = None,
    dscp: int = 0,
    endpoints: FlowEndpoints | None = None,
) -> _Decision:
    """Enumerate the interpreter's weighted decisions, preserving packet state.

    The packet interpreter remains the only implementation of local actions.
    Selection is pure: each branch replays a finite prefix of choices. TTL is
    intentionally absent from FLUID identity; the walk detects repeated forwarding states.
    """
    from netlab_sim._model.network import _View

    if packet_state.wire:
        af, dst = packet_state.wire[0], packet_state.wire[2]
    view = _View(state, device, endpoints)
    fib = view.fib(6 if packet_state.outer else af)
    entry = (
        fib.lookup(packet_state.active_da if packet_state.outer else dst)
        if fib
        else None
    )
    group = fib.group(entry) if fib and entry else None
    sr_fib = view.fib(6)
    steering_packet = None
    has_steering = False
    if (
        sr_fib
        and sr_fib.steering
        and packet_state.stage in (ORIGINATED, TRANSIT, AFTER_DECAP)
    ):
        steering_packet = (
            _packet_from_token(packet_state.wire)
            if packet_state.wire
            else (
                template
                or PacketTemplate(af, 0, dst, payload_size=payload_size, dscp=dscp)
            ).to_packet()
        )
        has_steering = fw.steering_policy(view, steering_packet) is not None
    if not (
        packet_state.outer
        or packet_state.srh_entries
        or packet_state.wire
        and af == AddressFamily.IPV6
        and packet_state.wire[7]
        or steer is not None
        and packet_state.stage == ORIGINATED
        or has_steering
        or entry
        and (entry.action == fw.SRV6_LOCAL or isinstance(entry.program, PolicyRef))
        or group
        and any(a.encap is not None for a in group.adjacencies)
    ):
        return _egress_edges(
            state,
            device,
            packet_state,
            af,
            dst,
            payload_size,
            template=template,
            dscp=dscp,
            view=view,
        )
    inner = (
        template
        or PacketTemplate(
            af,
            _source_address(state, device, af),
            dst,
            payload_size=payload_size,
            dscp=dscp,
        )
    ).to_packet()
    packet = inner
    if packet_state.wire:
        packet = steering_packet or _packet_from_token(packet_state.wire)
    elif packet_state.outer:
        srh = None
        if packet_state.srh_entries:
            sl, le, nh, flags, tag, *entries = packet_state.continuation
            srh = SRH(tuple(entries), sl, le, flags, tag, nh)
        packet = IPv6Packet(
            0,
            packet_state.active_da,
            43 if srh else 4 if af == 4 else 41,
            payload=inner,
            srh=srh,
            traffic_class=dscp << 2,
            hop_limit=255,
        )
    branches: list[tuple[tuple[int, ...], Fraction]] = [((), Fraction(1))]
    edges: list[_Edge] = []
    drops: list[_Terminal] = []
    while branches:
        choices, share = branches.pop()
        cursor = 0

        def select(_domain, _key, weights, choices=choices):
            nonlocal cursor
            if len(weights) == 1:
                return 0
            if cursor == len(choices):
                raise _Branch(weights)
            choice = choices[cursor]
            cursor += 1
            return choice

        observed: list[tuple[int, int]] = []
        try:
            result = fw.forward_ip(
                view,
                packet,
                None,
                packet_state.stage,
                policy=steer if packet_state.stage == ORIGINATED else None,
                select=select,
                fluid=True,
                policies=observed,
            )
        except _Branch as branch:
            total = sum(branch.weights)
            for i in reversed(range(len(branch.weights))):
                branches.append(
                    (choices + (i,), share * Fraction(branch.weights[i], total))
                )
            continue
        history = tuple(
            sorted(set(packet_state.policies) | {(device, c, e) for c, e in observed})
        )
        if result.edge_id is None:
            reason = (
                fw.DELIVER
                if result.outcome == fw.DELIVER
                else result.reason or fw.NO_ROUTE
            )
            drops.append(_Terminal(reason, share, history, choices))
            continue
        assert result.packet is not None and result.peer is not None
        output = result.packet
        successor = _state_from_packet(output, TRANSIT, history)
        edges.append(
            _Edge(
                result.edge_id,
                result.peer[0],
                share,
                result.reason if result.outcome == fw.DROP else None,
                frame_size(output),
                successor,
                choices,
            )
        )
    return fw.TRANSMIT, entry, edges, drops


def _capacity_units(rate: int | float | Fraction, q: Fraction) -> int:
    """Whole units of *q* that a capacity holds: floats read exactly, rounded down."""
    num, den = rate.as_integer_ratio()
    return (num * q.denominator) // (den * q.numerator)


def _offer_units(rate: int | float | Fraction, q: Fraction) -> int:
    """Whole units of *q* needed to send a rate: floats read exactly, rounded up."""
    num, den = rate.as_integer_ratio()
    return -(-(num * q.denominator) // (den * q.numerator))


def _highest_averages(units: int, weights: list[int] | list[Fraction]) -> list[int]:
    """Allocate whole units by weight / (already allocated + 1), in input tie order.

    All the quotients for the proportional floors are at least total/units,
    and all the remaining quotients are smaller. Thus only the fewer than
    len(weights) units after the floors need the priority queue.
    """
    total = sum(weights)
    if not units or not total:
        return [0] * len(weights)
    if len(weights) == 1:
        return [units]
    allocated = [w * units // total for w in weights]
    rest = units - sum(allocated)
    if rest:
        queue = [
            (-Fraction(w, allocated[i] + 1), i) for i, w in enumerate(weights) if w
        ]
        heapq.heapify(queue)
        for _ in range(rest):
            _, i = queue[0]
            allocated[i] += 1
            heapq.heapreplace(queue, (-Fraction(weights[i], allocated[i] + 1), i))
    return allocated


def _split_legs(units: int, egress: list[_Edge], drops: list[_Terminal]) -> list[int]:
    """Apply the split to each installed group, including nested bundle choices."""
    branches = [leg.branch for leg in egress] + [drop.branch for drop in drops]
    weights = [leg.fraction for leg in egress] + [drop.fraction for drop in drops]
    if not any(branches):
        indices = sorted(
            range(len(egress)), key=lambda i: (egress[i].peer, egress[i].edge_id)
        )
        indices.extend(range(len(egress), len(weights)))
        ordered = _highest_averages(units, [weights[i] for i in indices])
        amounts = [0] * len(weights)
        for i, n in zip(indices, ordered, strict=True):
            amounts[i] = n
        return amounts

    amounts = [0] * len(weights)

    def allocate(indices: list[int], count: int, depth: int) -> None:
        if len(indices) == 1:
            amounts[indices[0]] = count
        elif count:
            groups = [
                list(group)
                for _, group in groupby(indices, key=lambda i: branches[i][depth])
            ]
            shares = [sum((weights[i] for i in group), Fraction(0)) for group in groups]
            for group, n in zip(groups, _highest_averages(count, shares), strict=True):
                allocate(group, n, depth + 1)

    allocate(sorted(range(len(weights)), key=branches.__getitem__), units, 0)
    return amounts


def _ambiguous_group(paths: set[tuple[_Vertex, ...]]) -> _Vertex | None:
    """Can two positive shares exchange suffixes and change a closing leg?

    Such an exchange preserves the group's counts on every outgoing leg.
    Comparing a suffix with its actual prefix and an alternate prefix avoids
    refusing merely because routes merged, or because a zero-share exit exists.
    """
    visits: dict[_Vertex, set[tuple[frozenset[_Vertex], tuple[_Vertex, ...]]]] = (
        defaultdict(set)
    )
    for path in sorted(paths):
        prefix: set[_Vertex] = set()
        for i, vertex in enumerate(path):
            if vertex in prefix:
                break
            prefix.add(vertex)
            visits[vertex].add((frozenset(prefix), path[i + 1 :]))

    def closing(prefix: frozenset[_Vertex], suffix: tuple[_Vertex, ...]) -> int:
        # A recorded suffix never revisits itself until its last hop. A new
        # prefix can move the repeat earlier or let the old closing hop pass.
        seen = set(prefix)
        for i, vertex in enumerate(suffix):
            if vertex in seen:
                return i
            seen.add(vertex)
        return len(suffix)

    for vertex, alternatives in visits.items():
        prefixes = {prefix for prefix, _ in alternatives}
        if len(prefixes) > 1:
            for prior, suffix in alternatives:
                actual = closing(prior, suffix)
                if any(closing(other, suffix) != actual for other in prefixes):
                    return vertex
    return None


def _edge_loc(edge_id: int) -> str:
    """Drop location for a directed edge; device names cannot contain ``:``."""
    return f'edge:{edge_id}'


def edge_of_location(where: str) -> int | None:
    """Edge id of a drop location, or ``None`` for a device location."""
    return int(where[5:]) if where.startswith('edge:') else None


def _tarjan(
    nodes: list[_Vertex], succ: dict[_Vertex, list[_Vertex]]
) -> list[list[_Vertex]]:
    """Strongly connected components in reverse topological order (Tarjan),
    with an explicit stack so a forwarding chain of any length works."""
    index: dict[_Vertex, int] = {}
    low: dict[_Vertex, int] = {}
    on_stack: set[_Vertex] = set()
    stack: list[_Vertex] = []
    comps: list[list[_Vertex]] = []
    counter = 0
    for root in nodes:
        if root in index:
            continue
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        work: list[tuple[_Vertex, Iterator[_Vertex]]] = [
            (root, iter(succ.get(root, ())))
        ]
        while work:
            v, it = work[-1]
            descended = False
            for w in it:
                if w not in index:
                    index[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    work.append((w, iter(succ.get(w, ()))))
                    descended = True
                    break
                if w in on_stack:
                    low[v] = min(low[v], index[w])
            if descended:
                continue
            work.pop()
            if work:
                u = work[-1][0]
                low[u] = min(low[u], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                comps.append(sorted(comp))
    return comps


_Key = TypeVar('_Key')


def _accumulate(totals: dict[_Key, Fraction], key: _Key, share: Fraction) -> None:
    """Most directions see just one share. Add only where paths meet."""
    prior = totals.get(key)
    totals[key] = share if prior is None else prior + share


def walk_class(
    state: NetworkState,
    af: int,
    dst: int,
    payload_size: int,
    sources: dict[str, Fraction],
    *,
    template: PacketTemplate | None = None,
    steer: PolicyRef | None = None,
    step: _Step | None = None,
    dscp: int = 0,
    units: int | None = None,
    allowances: _Limits | None = None,
    expanded: dict[_Vertex, _Decision] | None = None,
    demand_id: str = '',
    endpoints: FlowEndpoints | None = None,
) -> ClassResult:
    """Walk one class, propagating original payload fractions (packet rate).

    ``allowances`` gives the passing quanta of a claim's entries on binding
    directions. Two tunnels over one edge are two entries.
    Components run in topological order, with stable vertex and leg order.

    ``step`` is the SR expansion seam. It must be a pure finite derivation of
    the immutable snapshot, including complete continuation in every vertex.
    """
    if template is not None:
        af, dst, payload_size = template.af, template.dst, inner_payload_size(template)
        dscp = template.dscp
    if step is None:
        # Use the same header identity before and after either expansion path.
        # The only origin-specific FLUID action is the demand override: TTL is
        # excluded, and ingress steering runs at both origin and transit.
        # All sources of this class share its continuation, so a common tail
        # is expanded once rather than once per source loopback address.
        initial = _state_from_packet(
            (
                template
                or PacketTemplate(af, 0, dst, payload_size=payload_size, dscp=dscp)
            ).to_packet(),
            ORIGINATED if steer is not None else TRANSIT,
        )
    else:
        initial = (
            _state_from_packet(template.to_packet(), ORIGINATED)
            if template is not None
            and (template.inner is not None or template.srh is not None)
            else _PacketState(af)
        )
    expand = (
        step
        if step is not None
        else (
            partial(_forward_edges, endpoints=endpoints)
            if endpoints is not None
            else _forward_edges
        )
    )
    decisions: dict[_Vertex, _Decision] = {}
    succ: dict[_Vertex, list[_Vertex]] = {}
    order: list[_Vertex] = []
    frontier = [(d, initial) for d in sorted(sources)]
    seen: set[_Vertex] = set()
    while frontier:
        v = frontier.pop()
        d, packet_state = v
        if v in seen or d not in state.devices:
            continue
        seen.add(v)
        order.append(v)
        dec = expanded.get(v) if expanded is not None else None
        if dec is None:
            dec = expand(
                state,
                d,
                packet_state,
                af,
                dst,
                payload_size,
                template=template,
                steer=steer,
                dscp=dscp,
            )
            if expanded is not None:
                expanded[v] = dec
        decisions[v] = dec
        nxt = sorted({(e.peer, e.packet_state) for e in dec[2] if e.blocked is None})
        succ[v] = nxt
        frontier.extend(n for n in nxt if n not in seen)
    comps = _tarjan(sorted(order), succ)
    comp_of: dict[_Vertex, int] = {}
    cyclic: set[int] = set()
    for i, comp in enumerate(comps):
        for v in comp:
            comp_of[v] = i
        if len(comp) > 1 or (comp and comp[0] in succ.get(comp[0], ())):
            cyclic.add(i)
    inflow = {(s, initial): f for s, f in sources.items()}
    edges: dict[int, Fraction] = {}
    carried: dict[int, Fraction] = {}
    transmissions: list[_Transmission] = []
    zero = Fraction(0)
    policy_outcomes: dict[tuple[str, int, int, str, str], Fraction] = defaultdict(
        Fraction
    )

    def observe(history, reason, where, fraction):
        for device, color, endpoint in history:
            policy_outcomes[(device, color, endpoint, reason, where)] += fraction

    delivered = zero
    drops: dict[tuple[str, str], Fraction] = defaultdict(Fraction)
    remaining = {edge: dict(entries) for edge, entries in (allowances or {}).items()}
    # History cannot matter after leaving a component. The acyclic path
    # merges all arrivals before splitting and need not track a path.
    for ci in reversed(range(len(comps))):
        arrivals: dict[_Vertex, int] = {}
        allocations: dict[_Vertex, list[int]] = {}
        paths: set[tuple[_Vertex, ...]] = set()
        work: list[tuple[_Vertex, Fraction, tuple[_Vertex, ...]]] = [
            (v, q, (v,) if ci in cyclic else ())
            for v in reversed(comps[ci])
            if (q := inflow.get(v, zero))
        ]
        while work:
            v, q, trail = work.pop()
            action, _, egress, node_drops = decisions[v]
            if action == fw.DELIVER:
                delivered += q
                observe(v[1].policies, fw.DELIVER, v[0], q)
                if trail and units is not None:
                    paths.add(trail)
                continue
            if units is None:
                leg_shares = [q * e.fraction for e in egress]
                local_shares = [q * d.fraction for d in node_drops]
            else:
                count = int(q * units)
                if trail:
                    # The highest-averages allocation is house-monotone.
                    # Each arrival can take the new slots of the signed
                    # aggregate without taking back any previous allocation.
                    total = arrivals.get(v, 0) + count
                    arrivals[v] = total
                    slots = _split_legs(total, egress, node_drops)
                    prior = allocations.get(v, [0] * len(slots))
                    counts = [new - old for new, old in zip(slots, prior, strict=True)]
                    allocations[v] = slots
                else:
                    counts = _split_legs(count, egress, node_drops)
                leg_shares = [Fraction(n, units) for n in counts[: len(egress)]]
                local_shares = [Fraction(n, units) for n in counts[len(egress) :]]
            for terminal, share in zip(node_drops, local_shares, strict=True):
                if not share:
                    continue
                if trail and units is not None:
                    paths.add(trail)
                observe(terminal.history, terminal.reason, v[0], share)
                if terminal.reason == fw.DELIVER:
                    delivered += share
                else:
                    drops[(terminal.reason, v[0])] += share
            if action == fw.DROP:
                continue
            for leg, (e, share) in enumerate(zip(egress, leg_shares, strict=True)):
                if not share:
                    continue
                entry = v, leg
                _accumulate(edges, e.edge_id, share)
                successor = (e.peer, e.packet_state)
                where = _edge_loc(e.edge_id)
                if e.blocked is not None:
                    if trail and units is not None:
                        paths.add(trail)
                    drops[(e.blocked, where)] += share
                    observe(e.packet_state.policies, e.blocked, where, share)
                    transmissions.append(
                        _Transmission(e.edge_id, e.frame_size, share, zero)
                    )
                    continue
                carried_share = share
                left = remaining.get(e.edge_id, {})
                row = entry if entry in left else None
                if units is not None and row in left:
                    passing = min(int(share * units), left[row])
                    left[row] -= passing
                    carried_share = Fraction(passing, units)
                    excess = share - carried_share
                    if excess:
                        drops[(fw.CONGESTION, where)] += excess
                        observe(e.packet_state.policies, fw.CONGESTION, where, excess)
                _accumulate(carried, e.edge_id, carried_share)
                transmissions.append(
                    _Transmission(e.edge_id, e.frame_size, share, carried_share, entry)
                )
                if trail and units is not None and carried_share < share:
                    paths.add(trail)
                if not carried_share:
                    continue
                if successor in trail:
                    drops[(fw.LOOP, where)] += carried_share
                    observe(e.packet_state.policies, fw.LOOP, where, carried_share)
                    if units is not None:
                        paths.add((*trail, successor))
                elif comp_of.get(successor) == ci:
                    work.append((successor, carried_share, (*trail, successor)))
                else:
                    _accumulate(inflow, successor, carried_share)
                    if trail and units is not None:
                        paths.add((*trail, successor))
        if paths and (group := _ambiguous_group(paths)) is not None:
            raise AmbiguousLoopShares(group[0], demand_id)
    return ClassResult(
        tuple(sorted(edges.items())),
        tuple(sorted(carried.items())),
        delivered,
        tuple(sorted((r, w, f) for (r, w), f in drops.items())),
        tuple(sorted({d for d, _packet_state in order})),
        tuple(sorted(sources.items())),
        policy_outcomes=tuple(
            (*key, value) for key, value in sorted(policy_outcomes.items())
        ),
        transmissions=tuple(transmissions),
        cacheable=step is None,
    )


@record
class DepToken:
    """What a class walk depends on at one device, as references compared
    by identity: the device's config, interfaces, FIBs and load balancers,
    and per link the link node, peer device config, physical port and its
    logical L3 owner. The walk reads these for availability and link-local
    address ownership. Nothing is copied."""

    config: Any
    interfaces: Any
    fibs: Any
    load_balancers: Any
    links: tuple[tuple[Any, Any, Any, Any], ...]
    """Link, peer device config, physical peer port and its L3 owner."""
    scoped_fibs: Any = None
    installed_eligibility: Any = None

    def same(self, other: DepToken) -> bool:
        if not (
            self.config is other.config
            and self.interfaces is other.interfaces
            and self.fibs is other.fibs
            and self.scoped_fibs is other.scoped_fibs
            and self.installed_eligibility is other.installed_eligibility
            and self.load_balancers is other.load_balancers
            and len(self.links) == len(other.links)
        ):
            return False
        for (a, ac, an, ao), (b, bc, bn, bo) in zip(
            self.links, other.links, strict=True
        ):
            if a is not b or ac is not bc or an is not bn or ao is not bo:
                return False
        return True


def dep_token(state: NetworkState, device: str) -> DepToken:
    dev = state.devices[device]
    links: list[tuple[Any, Any, Any, Any]] = []
    for name, _node in dev.interfaces.sorted_items():
        link = derive.link_of(state, device, name)
        if link is None:
            continue
        peer = link.other((device, name))
        pdev = state.devices.get(peer[0])
        pnode = pdev.interfaces.get(peer[1]) if pdev is not None else None
        owner = derive.l3_owner(state, *peer) if pnode is not None else None
        links.append((link, pdev.config if pdev is not None else None, pnode, owner))
    return DepToken(
        dev.config,
        dev.interfaces,
        dev.fibs,
        dev.load_balancers,
        tuple(links),
        dev.scoped_fibs,
        dev.installed_eligibility,
    )


# ---------------------------------------------------------------------------
# HASH walk
# ---------------------------------------------------------------------------


def walk_hash(
    state: NetworkState,
    demand: Demand,
    views: Any,
    max_hops: int = 64,
    residual: list[float] | None = None,
    *,
    wire: tuple[dict[int, float], dict[int, float]] | None = None,
    quanta: int | None = None,
    policy_outcomes: dict[tuple[str, int, int, str, str], float] | None = None,
) -> tuple[dict[int, float], dict[int, float], float, dict[tuple[str, str], float]]:
    """Per microflow forward-step execution; returns edge offered/carried
    payload rates, delivered payload rate and drops. With ``residual``
    each hop is clipped against the remaining payload capacity. When quanta
    are supplied, return payload counts and wire-equivalent counts instead."""
    template = demand.template or PacketTemplate(
        demand.af,
        _source_address(state, demand.source, demand.af),
        demand.dst,
        dscp=demand.dscp,
        payload_size=demand.payload_size,
    )
    payload_size = inner_payload_size(template)
    per_flow = float(demand.rate) / demand.flows
    base, remainder = divmod(quanta or 0, demand.flows)
    offered: dict[int, float] = defaultdict(int)
    carried: dict[int, float] = defaultdict(int)
    wire_offered: dict[tuple[int, int], float] = defaultdict(int)
    wire_carried: dict[tuple[int, int], float] = defaultdict(int)
    delivered: float = 0
    drops: dict[tuple[str, str], float] = defaultdict(int)
    for i in range(demand.flows):
        packet = template.to_packet(i)
        current = demand.source
        ingress: str | None = None
        frame: EthernetFrame | None = None
        outcome = fw.DROP
        reason: str | None = fw.LOOP
        where = current
        rate = per_flow if quanta is None else base + (i < remainder)
        if not rate:
            continue
        history: set[tuple[str, int, int]] = set()
        for _ in range(max_hops):
            view = views(current)
            observed: list[tuple[int, int]] = []
            if frame is None:
                res = (
                    fw.forward_ip(
                        view,
                        packet,
                        None,
                        ORIGINATED,
                        policy=demand.steer,
                        policies=observed,
                    )
                    if policy_outcomes is not None or demand.steer is not None
                    else fw.forward_ip(view, packet, None, ORIGINATED)
                )
            else:
                assert ingress is not None
                res = (
                    fw.receive_frame(view, ingress, frame, policies=observed)
                    if policy_outcomes is not None
                    else fw.receive_frame(view, ingress, frame)
                )
            history.update((current, c, e) for c, e in observed)
            where = current
            frame_len = 0
            if res.edge_id is not None:
                offered[res.edge_id] += rate
                if wire is not None:
                    assert res.packet is not None
                    frame_len = frame_size(res.packet)
                    wire_offered[(res.edge_id, frame_len)] += rate
            if res.outcome != fw.TRANSMIT:
                outcome, reason = res.outcome, res.reason
                if res.edge_id is not None:
                    where = _edge_loc(res.edge_id)
                break
            assert (
                res.edge_id is not None
                and res.peer is not None
                and res.packet is not None
            )
            if residual is not None:
                cap = residual[res.edge_id]
                if rate > cap:
                    fits = max(cap, 0)
                    drops[(fw.CONGESTION, _edge_loc(res.edge_id))] += rate - fits
                    if policy_outcomes is not None:
                        for dev, c, e in history:
                            k = (dev, c, e, fw.CONGESTION, _edge_loc(res.edge_id))
                            policy_outcomes[k] = (
                                policy_outcomes.get(k, 0.0) + rate - fits
                            )
                    residual[res.edge_id] = 0
                    rate = fits
                else:
                    residual[res.edge_id] = cap - rate
            carried[res.edge_id] += rate
            if wire is not None:
                wire_carried[(res.edge_id, frame_len)] += rate
            packet = res.packet
            ethertype = (
                ETHERTYPE_IPV4 if isinstance(packet, IPv4Packet) else ETHERTYPE_IPV6
            )
            frame = EthernetFrame(res.mac_dst or 0, res.mac_src or 0, ethertype, packet)
            current, ingress = res.peer
        if policy_outcomes is not None:
            for dev, c, e in history:
                k = (
                    dev,
                    c,
                    e,
                    fw.DELIVER if outcome == fw.DELIVER else reason or fw.LOOP,
                    where,
                )
                policy_outcomes[k] = policy_outcomes.get(k, 0.0) + rate
        if outcome == fw.DELIVER:
            delivered += rate
        else:
            drops[(reason or fw.LOOP, where)] += rate
    if wire is not None:
        # Aggregate equal-sized transmissions before scaling, preserving the
        # plain-IP arithmetic even for many microflows sharing an edge.
        for rates, output in zip((wire_offered, wire_carried), wire, strict=True):
            for (edge, size), payload_rate in sorted(rates.items()):
                output[edge] = output.get(edge, 0.0) + payload_rate * (
                    size / payload_size
                )
    return offered, carried, delivered, drops


def _source_address(state: NetworkState, device: str, af: int) -> int:
    from netlab_sim._model.interfaces import LoopbackNode

    dev = state.devices[device]
    for node in dev.interfaces.values():
        if isinstance(node, LoopbackNode):
            addrs = node.config.ipv4 if af == AddressFamily.IPV4 else node.config.ipv6
            if addrs:
                return addrs[0][0]
    for node in dev.interfaces.values():
        addrs = node.config.ipv4 if af == AddressFamily.IPV4 else node.config.ipv6
        if addrs:
            return addrs[0][0]
    return 0


# ---------------------------------------------------------------------------
# derive_placement
# ---------------------------------------------------------------------------


def _wire_rates(
    result: ClassResult | SourceResult,
    payload_size: int,
    rate: float,
) -> tuple[dict[int, float], dict[int, float]]:
    """Scale each transmission's packet rate by its own frame length.

    When all transmissions have the same framing, aggregate the exact
    fractions first, so plain-IP results keep their exact floating-point values.
    """
    frames = {t.frame_size for t in result.transmissions}
    if len(frames) == 1:
        wire = frames.pop() / payload_size
        return (
            {e: float(fr) * rate * wire for e, fr in result.edges},
            {e: float(fr) * rate * wire for e, fr in result.carried},
        )
    offered: dict[int, float] = defaultdict(float)
    carried: dict[int, float] = defaultdict(float)
    for t in result.transmissions:
        wire = t.frame_size / payload_size
        offered[t.edge_id] += float(t.offered) * rate * wire
        carried[t.edge_id] += float(t.carried) * rate * wire
    return offered, carried


class _FlowUnits(NamedTuple):
    offered: dict[int, int]
    carried: dict[int, int]
    delivered: int
    drops: dict[tuple[str, str], int]
    wire: tuple[dict[int, float], dict[int, float]]
    policies: tuple
    walk: ClassResult | SourceResult | None


def _excused_addresses(state: NetworkState) -> set[tuple[int, int]]:
    if all(d.config.enabled for d in state.devices.values()):
        return set()
    live: set[tuple[int, int]] = set()
    down: set[tuple[int, int]] = set()
    for dev in state.devices.values():
        addresses = live if dev.config.enabled else down
        for port in dev.interfaces.values():
            addresses.update((AddressFamily.IPV4, addr) for addr, _ in port.config.ipv4)
            addresses.update((AddressFamily.IPV6, addr) for addr, _ in port.config.ipv6)
        # A static receive host route also names a local address. Mesh
        # destinations use these routes to keep their addresses out of the IGP.
        for af, rib in dev.ribs.items():
            local = rib.clients.get(STATIC)
            if local:
                bits = AddressFamily(af).bits
                addresses.update(
                    (af, route.prefix[0])
                    for route in local.values()
                    if route.prefix[1] == bits
                    and all(hop.special == RECEIVE_NH for hop in route.nexthops)
                )
    return down - live


def _in_series(entries: list[_Entry], decisions: dict[_Vertex, _Decision]) -> bool:
    """Whether traffic of one entry comes to another one later on its way."""
    others = {vertex for vertex, _ in entries}
    work = list(entries)
    seen: set[_Vertex] = set()
    while work:
        vertex, leg = work.pop()
        edge = decisions[vertex][2][leg]
        successor = edge.peer, edge.packet_state
        if edge.blocked is not None or successor in seen or successor not in decisions:
            continue
        if successor in others:
            return True
        seen.add(successor)
        work += ((successor, i) for i in range(len(decisions[successor][2])))
    return False


def _route(
    entry: _Entry, decisions: dict[_Vertex, _Decision]
) -> tuple[tuple[str, int], ...]:
    """The routers and edges that an entry goes over, until its traffic splits."""
    vertex, leg = entry
    hops: list[tuple[str, int]] = []
    seen: set[_Vertex] = set()
    while True:
        seen.add(vertex)
        edge = decisions[vertex][2][leg]
        hops.append((edge.peer, edge.edge_id))
        vertex, leg = (edge.peer, edge.packet_state), 0
        if (
            edge.blocked is not None
            or vertex in seen
            or vertex not in decisions
            or len(decisions[vertex][2]) != 1
        ):
            return tuple(hops)


def _integral(walk: ClassResult | SourceResult, units: int) -> bool:
    # Each leg must be exact, not merely the sum over its physical direction.
    return all(units % t.offered.denominator == 0 for t in walk.transmissions) and all(
        units % share.denominator == 0 for _, _, share in walk.drops
    )


def derive_placement(
    state: NetworkState,
    admission: Admission = 'none',
    views: Any = None,
    detail: bool = True,
    *,
    q: Fraction | float | int = 1,
    fluid_step: _Step | None = None,
) -> NetworkState:
    """Place every claim on the installed forwarding in the current case."""
    if admission not in ('none', 'controlled'):
        raise ValueError(f'unknown admission {admission!r}')
    if isinstance(q, bool) or not isinstance(q, (int, float, Fraction)):
        raise ValueError('q must be a positive finite number')
    try:
        quantum = Fraction(q)
    except (ValueError, OverflowError):
        raise ValueError('q must be a positive finite number') from None
    if quantum <= 0:
        raise ValueError('q must be a positive finite number')
    previous: PlacementReport | None = state.placement
    n, edge_links, caps = _edge_tables(state)
    residual = [_capacity_units(cap, quantum) for cap in caps]
    for edge, units in enumerate(residual):
        if not units and caps[edge] > 0:
            raise ValueError(
                f'link {edge_links[edge]}: positive capacity {caps[edge]} is below '
                f'one unit of the quantum {quantum}'
            )
    caps = [float(count * quantum) for count in residual]
    offered = [0] * n
    carried = [0] * n
    wire_offered = [0.0] * n
    wire_carried = [0.0] * n
    dropped = [0] * n
    results: dict[str, DemandResult] = {}
    classes: dict[tuple, ClassResult] = {}
    tokens: dict[str, DepToken] = {}
    by_reason: dict[str, int] = defaultdict(int)
    delivered_total = 0
    demands = sorted(state.demands.values(), key=lambda d: (d.priority, d.id))
    unavailable = _excused_addresses(state)
    sizes: dict[str, int] = {}
    active: list[Demand] = []
    groups: dict[tuple, list[Demand]] = defaultdict(list)
    scoped = bool(state.routing_domains)

    def class_key(demand: Demand) -> tuple:
        key = demand.class_key
        # A current mask is not a class identity: downstream routers can be
        # using different installed generations for the same endpoints.
        return (key, demand.endpoints) if scoped else key

    for d in demands:
        count = _offer_units(d.rate, quantum)
        source = state.devices.get(d.source)
        dst = d.template.dst if d.template is not None else d.dst
        af = d.template.af if d.template is not None else d.af
        is_excused = (source is not None and not source.config.enabled) or (
            af,
            dst,
        ) in unavailable
        if not count or is_excused:
            results[d.id] = DemandResult(
                d.id, 0.0, (), excused=float(count * quantum) if is_excused else 0.0
            )
            continue
        sizes[d.id] = count
        active.append(d)
        if d.mode == FLUID:
            groups[class_key(d)].append(d)
    if views is None:
        from netlab_sim._model.network import _View

        def _default_views(d: str) -> Any:
            return _View(state, d)

        views = _default_views

    geometry: dict[tuple, dict[_Vertex, _Decision]] = {}
    supports: dict[tuple, dict[str, SourceResult]] = {}

    def walk(
        d: Demand,
        sources: dict[str, Fraction],
        units: int | None = None,
        limits: _Limits | None = None,
    ) -> ClassResult:
        return walk_class(
            state,
            d.af,
            d.dst,
            d.payload_size,
            sources,
            template=d.template,
            steer=d.steer,
            step=fluid_step,
            dscp=d.dscp,
            units=units,
            allowances=limits,
            expanded=geometry.setdefault(class_key(d), {}),
            demand_id=d.id,
            endpoints=d.endpoints if scoped else None,
        )

    for key in sorted(groups):
        members = groups[key]
        source_counts: dict[str, int] = defaultdict(int)
        for d in members:
            source_counts[d.source] += sizes[d.id]
        total = sum(source_counts.values())
        sources = {
            node: Fraction(count, total) for node, count in source_counts.items()
        }
        src_items = tuple(sorted(sources.items()))
        cached = previous.classes.get(key) if previous is not None else None
        if (
            cached is not None
            and fluid_step is None
            and cached.cacheable
            and cached.sources == src_items
            and _deps_valid(previous, cached, state, tokens)
        ):
            unit_walk = cached
        else:
            unit_walk = walk(members[0], sources)
        for dev in unit_walk.visited:
            if dev not in tokens:
                tokens[dev] = dep_token(state, dev)
        per_source = dict(unit_walk.per_source)
        if len(sources) > 1 and not per_source:
            for node in sorted(sources):
                separate = walk(members[0], {node: Fraction(1)})
                per_source[node] = SourceResult(
                    separate.edges,
                    separate.carried,
                    separate.delivered,
                    separate.drops,
                    transmissions=separate.transmissions,
                    policy_outcomes=separate.policy_outcomes,
                )
            unit_walk = dataclasses.replace(
                unit_walk, per_source=tuple(per_source.items())
            )
        supports[key] = per_source
        classes[key] = (
            cached if cached is not None and unit_walk == cached else unit_walk
        )

    def split_entries(d: Demand, edge: int, passing: int) -> dict[_Entry | None, int]:
        """Divide a demand's passing units on an edge among its entries there."""
        support = trial[d.id].walk
        sent: dict[_Entry, int] = {}
        for t in support.transmissions if support is not None else ():
            if t.edge_id == edge and t.entry is not None:
                sent[t.entry] = sent.get(t.entry, 0) + int(t.offered * sizes[d.id])
        entries = sorted(sent)
        if len(entries) < 2:
            return {None: passing}
        decisions = geometry.setdefault(class_key(d), {})
        if any(vertex not in decisions for vertex, _ in entries):
            walk(d, {d.source: Fraction(1)}, sizes[d.id])  # The support was cached.
        if _in_series(entries, decisions):
            return {None: passing}
        # By the names of the routers ahead, as next hops are. A packet state
        # holds SIDs, whose values follow the order of a router's ports.
        entries.sort(key=lambda entry: _route(entry, decisions))
        shares = _highest_averages(passing, [sent[entry] for entry in entries])
        return dict(zip(entries, shares, strict=True))

    def rates(d: Demand, limits: _Limits) -> _FlowUnits:
        count = sizes[d.id]
        rate = float(count * quantum)
        if d.mode == HASH:
            wire: tuple[dict[int, float], dict[int, float]] = ({}, {})
            outcomes = {} if state.srv6_consumers or d.steer is not None else None
            caps = [float('inf')] * n if limits else None
            if caps is not None:
                for e, entries in limits.items():
                    caps[e] = sum(entries.values())
            hash_views = views
            if scoped:
                from netlab_sim._model.network import _View

                hash_views = partial(_View, state, endpoints=d.endpoints)
            o, c, dv, dr = walk_hash(
                state,
                d,
                hash_views,
                residual=caps,
                wire=wire,
                policy_outcomes=outcomes,
                quanta=count,
            )
            factor = float(quantum)
            for column in wire:
                for edge in column:
                    column[edge] *= factor
            return _FlowUnits(
                {e: int(v) for e, v in o.items()},
                {e: int(v) for e, v in c.items()},
                int(dv),
                {key: int(v) for key, v in dr.items()},
                wire,
                tuple((*k, v * factor) for k, v in sorted((outcomes or {}).items())),
                None,
            )
        key = class_key(d)
        result: ClassResult | SourceResult = supports[key].get(d.source) or classes[key]
        # Continuous fractions are the exact discrete result only when no
        # operation needs a remainder and no unit has path history in a cycle.
        if (
            limits
            or any(reason == fw.LOOP for reason, _, _ in result.drops)
            or not _integral(result, count)
        ):
            result = walk(d, {d.source: Fraction(1)}, count, limits)
        payload = inner_payload_size(d.template) if d.template else d.payload_size
        return _FlowUnits(
            {e: int(fr * count) for e, fr in result.edges},
            {e: int(fr * count) for e, fr in result.carried},
            int(result.delivered * count),
            {(r, w): int(fr * count) for r, w, fr in result.drops},
            _wire_rates(result, payload, rate),
            _scaled_outcomes(result, rate),
            result,
        )

    for priority, group in groupby(active, key=lambda d: d.priority):
        members = list(group)
        row_of = {d.id: d.claim if d.claim is not None else d.id for d in members}
        source_of = {d.id: d.source for d in members}
        by_id = {d.id: d for d in members}
        reductions: dict[str, _Limits] = {}
        trial = {d.id: rates(d, {}) for d in members}
        seen: set[tuple] = set()
        contenders: set[str] = set()
        congested: set[str] = set()
        settled = False
        for _ in range(max(64, n + 1)):
            arrivals: dict[int, dict[str, list[tuple[str, int]]]] = {}
            for d in members:
                result = trial[d.id]
                # A physically unusable leg is path loss, not a capacity claim.
                usable = dict(result.offered)
                for (reason, where), amount in result.drops.items():
                    if reason not in (fw.CONGESTION, fw.LOOP):
                        edge = edge_of_location(where)
                        if edge is not None:
                            usable[edge] -= amount
                for e, count in usable.items():
                    if count:
                        arrivals.setdefault(e, {}).setdefault(row_of[d.id], []).append(
                            (d.id, count)
                        )
            next_limits: dict[str, _Limits] = {}
            for e, rows in arrivals.items():
                claims = sorted(rows.items())
                asks = [sum(count for _, count in sources) for _, sources in claims]
                if sum(asks) <= residual[e]:
                    continue
                names = [name for name, _ in claims]
                if admission == 'controlled':
                    raise ControlledAdmissionBinds(e, edge_links[e], priority, names)
                contenders.update(names)
                congested.add(edge_links[e])
                for (_, entries), ask, keep in zip(
                    claims, asks, _highest_averages(residual[e], asks), strict=True
                ):
                    if keep < ask:
                        by_source: dict[str, list[tuple[str, int]]] = defaultdict(list)
                        for name, count in entries:
                            by_source[source_of[name]].append((name, count))
                        sources = [
                            sorted(by_source[name]) for name in sorted(by_source)
                        ]
                        totals = [sum(count for _, count in rows) for rows in sources]
                        for source_rows, source_keep in zip(
                            sources, _highest_averages(keep, totals), strict=True
                        ):
                            amounts = [count for _, count in source_rows]
                            for (name, count), passing in zip(
                                source_rows,
                                _highest_averages(source_keep, amounts),
                                strict=True,
                            ):
                                if passing < count:
                                    next_limits.setdefault(name, {})[e] = split_entries(
                                        by_id[name], e, passing
                                    )
            if reductions == next_limits:
                settled = True
                break
            signature = tuple(
                (name, tuple((e, tuple(limits[e].items())) for e in sorted(limits)))
                for name, limits in sorted(next_limits.items())
            )
            if signature in seen:
                break
            seen.add(signature)
            for d in members:
                new = next_limits.get(d.id, {})
                if new != reductions.get(d.id, {}):
                    trial[d.id] = rates(d, new)
            reductions = next_limits
        if not settled:
            raise SharingDidNotSettle(
                priority, tuple(sorted(contenders)), tuple(sorted(congested))
            )

        for d in members:
            result = trial[d.id]
            for e, r in result.offered.items():
                offered[e] += r
            for e, r in result.carried.items():
                carried[e] += r
                residual[e] -= r
            for e, r in result.wire[0].items():
                wire_offered[e] += r
            for e, r in result.wire[1].items():
                wire_carried[e] += r
            for (reason, where), r in result.drops.items():
                eid = edge_of_location(where)
                if eid is not None:
                    dropped[eid] += r
                by_reason[reason] += r
            delivered_total += result.delivered
            results[d.id] = DemandResult(
                d.id,
                float(result.delivered * quantum),
                tuple(
                    sorted(
                        (reason, where, float(r * quantum))
                        for (reason, where), r in result.drops.items()
                    )
                ),
                tuple(
                    (e, float(r * quantum)) for e, r in sorted(result.offered.items())
                )
                if detail
                else (),
                _policy_deliveries(result.policies),
                offered=float(sizes[d.id] * quantum),
            )
    version = (previous.version + 1) if previous is not None else 1
    report = PlacementReport(
        version,
        admission,
        quantum,
        n,
        FloatArray.from_iterable(float(r * quantum) for r in offered),
        FloatArray.from_iterable(float(r * quantum) for r in carried),
        FloatArray.from_iterable(float(r * quantum) for r in dropped),
        FloatArray.from_iterable(caps),
        FloatArray.from_iterable(wire_offered),
        FloatArray.from_iterable(wire_carried),
        PMap(sorted(edge_links.items())),
        PMap(sorted(results.items())),
        PMap(sorted(classes.items())),
        PMap(sorted(tokens.items())),
        float(delivered_total * quantum),
        PMap((reason, float(r * quantum)) for reason, r in sorted(by_reason.items())),
    )
    return _publish(state, report)


def _publish(state: NetworkState, report: PlacementReport) -> NetworkState:
    previous = state.placement
    if previous is not None and _same_report(previous, report):
        if _same_cache(previous, report):
            return state
        # Same measurements, refreshed cache: keep version, carry the new
        # classes and dependency tokens so the next run can reuse them.
        return dataclasses.replace(
            state,
            placement=dataclasses.replace(
                previous, classes=report.classes, deps=report.deps
            ),
        )
    return dataclasses.replace(state, placement=report)


class ProfilePlacements:
    """Reuse complete reports within one run on unchanged forwarding."""

    def __init__(self, state: NetworkState):
        self._base = state
        self._reports: dict[tuple[Demand, ...], PlacementReport] = {}
        # A day of half-hour steps fits on typical networks. Bound both
        # the report count and total demand and directed-edge rows.
        rows = len(state.demands) + 2 * len(state.links)
        self._limit = min(64, 65536 // max(1, rows))
        if self._limit and state.placement is not None:
            self._reports[tuple(state.demands.values())] = state.placement

    def place(
        self, state: NetworkState, admission: Admission, q: Fraction | float | int
    ) -> NetworkState:
        if not self._limit:
            return derive_placement(state, admission, q=q)
        # The immutable roots cover physical failures, FIB installs,
        # tunnel changes and device configuration, even at a demand tick.
        base = self._base
        if (
            state.devices is not base.devices
            or state.links is not base.links
            or state.traffic_classes is not base.traffic_classes
            or state.routing_domains is not base.routing_domains
            or state.srv6_consumers is not base.srv6_consumers
        ):
            self._reports.clear()
            self._base = state
        key = tuple(state.demands.values())
        report = self._reports.get(key)
        if report is not None and report.admission == admission and report.q == q:
            version = state.placement.version + 1 if state.placement is not None else 1
            return _publish(state, dataclasses.replace(report, version=version))
        result = derive_placement(state, admission, q=q)
        if len(self._reports) == self._limit:
            self._reports.pop(next(iter(self._reports)))
        self._reports[key] = result.placement
        return result


def _same_cache(a: PlacementReport, b: PlacementReport) -> bool:
    if len(a.classes) != len(b.classes) or len(a.deps) != len(b.deps):
        return False
    if diff_pmap(a.classes, b.classes, by_identity=True):
        return False
    for k in diff_pmap(a.deps, b.deps, by_identity=True).keys:
        old = a.deps.get(k)
        new = b.deps.get(k)
        if old is None or new is None or not old.same(new):
            return False
    return True


def _deps_valid(
    previous: PlacementReport | None,
    cached: ClassResult,
    state: NetworkState,
    tokens: dict[str, DepToken],
) -> bool:
    if previous is None:
        return False
    for d in cached.visited:
        old = previous.deps.get(d)
        if old is None or d not in state.devices:
            return False
        current = tokens.get(d)
        if current is None:
            current = tokens[d] = dep_token(state, d)
        if not old.same(current):
            return False
    return True


def _same_report(a: PlacementReport, b: PlacementReport) -> bool:
    return (
        a.admission == b.admission
        and a.q == b.q
        and a.edge_count == b.edge_count
        and a.offered == b.offered
        and a.carried == b.carried
        and a.dropped == b.dropped
        and a.capacity == b.capacity
        and a.wire_offered == b.wire_offered
        and a.wire_carried == b.wire_carried
        and a.edge_links == b.edge_links
        and a.demands == b.demands
        and a.delivered_total == b.delivered_total
        and a.dropped_by_reason == b.dropped_by_reason
    )


__all__ = [
    'Demand',
    'DemandResult',
    'PlacementReport',
    'ClassResult',
    'SourceResult',
    'FLUID',
    'HASH',
    'derive_placement',
    'make_demand',
    'walk_class',
    'walk_hash',
    'ip_size',
    'edge_of_location',
    'BalancerKind',
]


def _policy_deliveries(outcomes: tuple) -> tuple[PolicyDelivery, ...]:
    grouped: dict[tuple[str, int, int], list[tuple[str, str, float]]] = defaultdict(
        list
    )
    for device, color, endpoint, reason, where, rate in outcomes:
        grouped[(device, color, endpoint)].append((reason, where, float(rate)))
    return tuple(
        PolicyDelivery(
            *key,
            sum(rate for reason, _, rate in values if reason == fw.DELIVER),
            tuple(
                (reason, where, rate)
                for reason, where, rate in values
                if reason != fw.DELIVER
            ),
        )
        for key, values in sorted(grouped.items())
    )


def _scaled_outcomes(walk: ClassResult | SourceResult, rate: float) -> tuple:
    return tuple(
        (d, c, e, r, w, float(f) * rate) for d, c, e, r, w, f in walk.policy_outcomes
    )


def _packet_token(packet: Any) -> tuple:
    """Forwarding-relevant FLUID continuation, independent of the producing path.

    FLUID enumerates choices by weight, never by hash, and its ingress rules
    match destination, DSCP and sport. Source addresses and flow labels (also
    those generated at ENCAP) cannot affect these decisions. Normalize them
    throughout the stack so converging sources share vertices before and after
    local actions. HASH retains the actual fields and TTL/hop-limit budgets.
    """
    payload = packet.payload
    tail = (
        (1, payload.sport, payload.dport)
        if isinstance(payload, L4Header)
        else (2, _packet_token(payload))
        if isinstance(payload, (IPv4Packet, IPv6Packet))
        else (0,)
    )
    if isinstance(packet, IPv4Packet):
        return (
            4,
            0,
            packet.dst,
            packet.protocol,
            packet.dscp,
            packet.ecn,
            packet.payload_size,
            tail,
        )
    srh = packet.srh
    header = (
        (
            srh.entries,
            srh.segments_left,
            srh.last_entry,
            srh.flags,
            srh.tag,
            srh.next_header,
        )
        if srh
        else ()
    )
    return (
        6,
        0,
        packet.dst,
        packet.next_header,
        packet.traffic_class,
        0,
        packet.payload_size,
        header,
        tail,
    )


def _packet_from_token(token: tuple):
    tail = token[-1]
    payload = (
        L4Header(tail[1], tail[2])
        if tail[0] == 1
        else _packet_from_token(tail[1])
        if tail[0] == 2
        else None
    )
    if token[0] == 4:
        return IPv4Packet(
            token[1],
            token[2],
            token[3],
            ttl=255,
            dscp=token[4],
            ecn=token[5],
            payload_size=token[6],
            payload=payload,
        )
    return IPv6Packet(
        token[1],
        token[2],
        token[3],
        hop_limit=255,
        traffic_class=token[4],
        flow_label=token[5],
        payload_size=token[6],
        srh=SRH(*token[7]) if token[7] else None,
        payload=payload,
    )


def _state_from_packet(
    packet: Any, stage: int, policies: tuple[tuple[str, int, int], ...] = ()
) -> _PacketState:
    inner = packet
    while isinstance(inner.payload, (IPv4Packet, IPv6Packet)):
        inner = inner.payload
    af = 4 if isinstance(inner, IPv4Packet) else 6
    outer = inner is not packet
    srh = packet.srh if isinstance(packet, IPv6Packet) else None
    return _PacketState(
        af,
        outer,
        len(srh.entries) if srh else 0,
        packet.dst,
        (),
        stage,
        policies,
        _packet_token(packet),
    )
