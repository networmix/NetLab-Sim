"""Flow placement: demands become per-edge offered, carried and dropped
rates by walking each forwarding-equivalence class over the FIBs.

FLUID demands with identical forwarding (same family, destination, DSCP
and packet template) share one class walk: destination-based forwarding
is linear in inflow, so a class is walked once with all its sources and
each demand's result is its rate times the class fractions. HASH demands
execute the forward step per microflow. In cyclic forwarding a share keeps its
own visited states and is lost after crossing the direction that closes its
loop. A state is what a router looks up, so a packet that comes back plain is
known to the router that took it out of a tunnel. Physical failures
(``LINK_DOWN`` / ``RX_DOWN``) and MTU are checked per edge, so stale routing
during debounce shows as drops.
"""

from __future__ import annotations

import dataclasses
import math
from collections import defaultdict
from dataclasses import dataclass, field
from fractions import Fraction
from functools import cache, partial
from importlib import import_module
from itertools import groupby
from typing import (
    Any,
    Callable,
    Collection,
    Container,
    Iterable,
    Literal,
    Mapping,
    NamedTuple,
    Sequence,
    TypeVar,
)

from netlab_sim._base.core import SimTime
from netlab_sim._model import derive
from netlab_sim._model import forwarding as fw
from netlab_sim._model.addressing import AddressFamily, to_int
from netlab_sim._model.contracts import STATIC
from netlab_sim._model.domains import FlowEndpoints
from netlab_sim._model.interfaces import (
    AdminState,
    OperState,
    PortChannelNode,
    l3_usable,
)
from netlab_sim._model.links import transfer_blocked
from netlab_sim._model.packets import (
    ETHERNET_HEADER,
    ETHERTYPE_IPV4,
    ETHERTYPE_IPV6,
    IPV4_HEADER,
    IPV6_HEADER,
    ORIGINATED,
    SRH,
    TRANSIT,
    EthernetFrame,
    IPv4Packet,
    IPv6Packet,
    L4Header,
    PacketTemplate,
    frame_size,
)
from netlab_sim._model.routing import RECEIVE_NH
from netlab_sim._model.srv6 import PolicyRef
from netlab_sim._model.state import (
    FloatArray,
    NetworkState,
    PMap,
    diff_pmap,
    empty_pmap,
    record,
)
from netlab_sim.bgp import (
    Step,
    Walk,
    components_of,
    entry_order,
    highest_averages,
    loss_groups,
    ordered_hops,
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
    """The placement could not establish a stable whole-unit allocation.

    ``rounds`` counts the rounds after which it gave up, or is None if they
    repeated an earlier state. ``at`` is the simulated time, if a run was going on.
    """

    at: SimTime | None = None

    def __init__(
        self,
        priority: int,
        claims: Iterable[str],
        links: Iterable[tuple[int, str]],
        rounds: int | None,
    ) -> None:
        self.priority, self.rounds = priority, rounds
        self.claims, self.links = tuple(sorted(claims)), tuple(sorted(links))
        super().__init__(f'loss iteration did not settle at priority {priority}')


class AmbiguousLoopShares(ValueError):
    """A full direction can pass different histories and change where traffic loops."""

    def __init__(self, router: str, demand: str, *, budget: int | None = None) -> None:
        self.router, self.demand, self.budget = router, demand, budget
        reason = (
            'different whole-unit divisions give different results'
            if budget is None
            else f'more than {budget} walks are needed to check the possible divisions'
        )
        self.reason = reason
        super().__init__(
            f'loop shares at group {router!r}, demand {demand!r}: {reason}'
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
    """Keep injections of the same leaf under one contention claim."""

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
            return base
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

    edges: tuple[tuple[int, _Amount], ...]
    carried: tuple[tuple[int, _Amount], ...]
    delivered: _Amount
    drops: tuple[tuple[str, str, _Amount], ...]
    transmissions: tuple[_Transmission, ...] = field(default=(), repr=False)
    policy_outcomes: tuple[tuple[str, int, int, str, str, _Amount], ...] = field(
        default=(), repr=False
    )
    """Internal accounting metadata; not part of the repr."""


@record
class ClassResult:
    """Result of one class walk: fractions of a unit payload rate, or counts of units."""

    edges: tuple[tuple[int, _Amount], ...]
    """``(edge_id, fraction of the class inflow attempted on the edge)`` per source-weighted unit."""
    carried: tuple[tuple[int, _Amount], ...]
    delivered: _Amount
    drops: tuple[tuple[str, str, _Amount], ...]
    """``(reason, device or edge id, fraction)``."""
    visited: tuple[str, ...]
    """Devices consulted by the walk; validity is checked against the report's dependency table."""
    sources: tuple[tuple[str, Fraction], ...] = ()
    per_source: tuple[tuple[str, SourceResult], ...] = ()
    """Exact per-source results, filled only when the class has several
    sources and loses traffic (otherwise every source is fully delivered)."""
    transmissions: tuple[_Transmission, ...] = field(default=(), repr=False)
    policy_outcomes: tuple[tuple[str, int, int, str, str, _Amount], ...] = field(
        default=(), repr=False
    )
    """Each leg's attempted/carried payload fraction and transmitted frame bytes.
    Packet rate on a leg is ``fraction * payload_rate / (8 * payload_size)``.
    Repeated uses of a physical edge remain separate transmissions."""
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


class _Inputs(NamedTuple):
    """What a placement reads apart from the routers that its traffic visits."""

    sizes: dict[str, int]
    """Whole units of the demands that send, by id."""
    demands: PMap[str, Demand]
    routing_domains: Any
    srv6_consumers: Any
    lsp_units: LspUnits | None

    def same(self, other: _Inputs) -> bool:
        return self.sizes == other.sizes and all(
            a is b for a, b in zip(self[1:], other[1:], strict=True)
        )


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
    inputs: _Inputs | None = field(default=None, repr=False)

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

    ``wire`` is the normalized header stack (``_packet_token``); the fields
    before it order vertices and legs without hash or id order. ``stage``
    distinguishes an unconsumed demand override from subsequent ingress;
    without that override ORIGINATED and TRANSIT are equivalent in FLUID.
    The policies that a packet went through are no part of it: they change no
    decision, and a router that meets the packet again must recognize it. ``lsp``
    is one, while units are numbered: LSPs that meet on a line lose separately.
    """

    inner_af: int
    outer: bool
    srh_entries: int
    active_da: int
    stage: int
    wire: tuple
    lsp: _Lsp | None = None
    """The endpoint and the position of the segment list that carries it, or the
    first position of several lists with the same segments that go on together."""

    def frame_size(self) -> int:
        if self.outer or self.srh_entries:
            return frame_size(_packet_from_token(self.wire))
        return _frame_size(self.inner_af, self.wire[6])


_Vertex = tuple[str, _PacketState]

_Policies = tuple[tuple[str, int, int], ...]
"""Policies as (device, color, endpoint), in order."""

_Amount = int | Fraction
"""A count of units, or a fraction of a unit payload rate."""

_Shares = dict[_Policies, _Amount]
"""How much of a share went through each set of policies, if any."""


class _Lsp(NamedTuple):
    """An LSP of the mesh that carries the traffic."""

    tail: int
    """Its address."""
    position: int
    """Its place among the LSPs in use that the head has to the tail."""
    head: str


_Bundle = tuple[int, tuple[str, int, int]]
"""The depth of a choice in a branch, and the policy whose lists it is among."""

LspUnits = Callable[[int, int, int], Sequence[int]]
"""How many of the units from a first number on each of some lists takes."""


class _Numbering(NamedTuple):
    """One sequence of units for each policy, through all demands that enter it."""

    share: LspUnits
    first: Mapping[tuple[str, int, int], int]
    """The units that earlier demands sent into each policy."""


_Entry = tuple[int, int]
"""One of a claim's ways onto an edge: a vertex of the plan and a leg of it."""

_Limits = dict[int, dict[_Entry | None, int]]
"""The units that may pass on binding edges, by entry. None stands for the
entries without a limit of their own, which take what is left in walk order."""


class _Share(NamedTuple):
    """What a demand brings to a full edge, and what of it goes on."""

    name: str
    asked: int
    passing: int


class _Transmission(NamedTuple):
    edge_id: int
    frame_size: int
    offered: _Amount
    carried: _Amount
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
    """The state in which the peer looks the packet up (``_taken_up``)."""

    branch: tuple[int, ...] = ()
    policies: _Policies = ()
    """The policies that this decision applied."""
    bundle: _Bundle | None = None
    lsp: _Lsp | None = None
    joins: int | None = None
    """An earlier leg that the units of this one go on with, once they are split."""


class _Terminal(NamedTuple):
    reason: str
    fraction: Fraction
    branch: tuple[int, ...] = ()
    policies: _Policies = ()
    bundle: _Bundle | None = None


_Decision = tuple[str, Any, list[_Edge], list[_Terminal]]


class _Plan(NamedTuple):
    """The vertices that a class reaches from its sources, in one order for all walks.

    Vertices are known by their numbers here, which follow their order.
    """

    vertices: tuple[_Vertex, ...]
    decisions: tuple[_Decision, ...]
    successors: tuple[tuple[int, ...], ...]
    """The vertex after each leg, or -1 beyond the known devices or a blocked leg."""
    components: tuple[tuple[tuple[int, ...], bool], ...]
    """Strongly connected vertices, first those that traffic meets first, and whether
    it can meet them again."""
    component_of: tuple[int, ...]
    starts: dict[str, int]
    visited: tuple[str, ...]
    splits_lsps: bool
    """Whether a router on the way of an LSP has several choices for its traffic."""
    lsps: tuple[_Lsp | None, ...]
    """The LSP whose traffic a vertex has, if it is on the way of one."""
    joined: bool
    """Whether LSPs with the same segments go on as one."""
    order: dict[tuple[_Entry, ...], tuple[_Entry, ...] | None]
    """The entries onto an edge in the order in which they share it, or None if
    traffic of one comes to another one later."""


def _egress_edges(
    state: NetworkState, device: str, packet_state: _PacketState, view: Any
) -> _Decision:
    """FIB decision at *device*: ``(action, entry, edges, node_drops)``."""
    if (blocked := view.blocked()) is not None:
        return (
            fw.DROP,
            None,
            [],
            [_Terminal(blocked, Fraction(1))],
        )
    af, dst = packet_state.wire[0], packet_state.wire[2]
    frame_len = packet_state.frame_size()
    ip_len = frame_len - ETHERNET_HEADER
    dev = state.devices[device]
    fib = view.fib(af)
    entry = fib.lookup(dst) if fib is not None else None
    if entry is None:
        return (
            fw.DROP,
            None,
            [],
            [_Terminal(fw.NO_ROUTE, Fraction(1))],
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
                )
            ],
        )
    if entry.action != fw.FORWARD:
        return (
            fw.DROP,
            entry,
            [],
            [_Terminal(fw.SRV6_UNSUPPORTED, Fraction(1))],
        )
    group = fib.group(entry) if fib is not None else None
    if group is None or not group.adjacencies:
        return (
            fw.DROP,
            entry,
            [],
            [_Terminal(fw.NO_ROUTE, Fraction(1))],
        )
    edges: list[_Edge] = []
    drops: list[_Terminal] = []
    legs, weights = fw.live_legs(view, group, af)
    if not legs:
        return (
            fw.DROP,
            entry,
            [],
            [_Terminal(fw.HARD_DRAIN, Fraction(1))],
        )
    total = sum(weights)
    if not total:
        return (
            fw.DROP,
            entry,
            [],
            [_Terminal(fw.NO_ROUTE, Fraction(1))],
        )

    rank = {leg: rank for rank, leg in enumerate(fw.tie_order(view, legs))}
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
                drops.append(_Terminal(fw.EGRESS_DOWN, share, branch))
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
            drops.append(_Terminal(fw.ADJ_UNRESOLVED, share, branch))
            continue
        if ip_len > egress.config.mtu:
            drops.append(_Terminal(fw.MTU_EXCEEDED, share, branch))
            continue
        if isinstance(egress, PortChannelNode):
            members = view.active_members(adj.interface)
            if not members:
                drops.append(_Terminal(fw.EGRESS_DOWN, share, branch))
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
                drops.append(_Terminal(fw.EGRESS_DOWN, member_share, choice))
                continue
            peer = link.other((device, member))
            if entry.connected and not (
                entry.connected_unicast(af, dst)
                and derive.peer_owns_address(state, peer, af, dst)
            ):
                drops.append(_Terminal(fw.ADJ_UNRESOLVED, member_share, choice))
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
    def __init__(self, weights: tuple[int, ...], alike: tuple[int, ...] = ()) -> None:
        self.weights = weights
        self.alike = alike


def _taken_up(view: Any, packet: Any) -> Any:
    """The packet that a router looks up when it gets *packet*.

    A router that ends a tunnel, or moves on to the next segment, then looks up
    the result as if it had arrived so. Both arrivals are one vertex: they are
    split together, and the second one closes a loop.
    """
    fib = view.fib(6) if isinstance(packet, IPv6Packet) else None
    while fib is not None and isinstance(packet, IPv6Packet):
        entry = fib.lookup(packet.dst)
        if (
            entry is None
            or entry.action != fw.SRV6_LOCAL
            or fw.steering_policy(view, packet) is not None
        ):
            break
        result = fw.local_sid(dataclasses.replace(packet, hop_limit=255), entry.sid)
        if (
            result.packet is None
            or result.action != fw.DECAP_LOOKUP
            and (
                result.action != fw.RELOOKUP
                # A packet that arrives is steered, and one moved on here is not.
                or fw.steering_policy(view, result.packet) is not None
            )
        ):
            break
        packet = result.packet
    return packet


def _forward_edges(
    state: NetworkState,
    device: str,
    packet_state: _PacketState,
    *,
    steer: PolicyRef | None = None,
    endpoints: FlowEndpoints | None = None,
    numbered: bool = False,
    apart: bool = False,
) -> _Decision:
    """Enumerate the interpreter's weighted decisions, preserving packet state.

    The packet interpreter remains the only implementation of local actions.
    Selection is pure: each branch replays a finite prefix of choices. TTL is
    intentionally absent from FLUID identity; the walk detects repeated forwarding states.
    LSPs that leave with the same segments go on as one state unless ``apart``.
    """
    from netlab_sim._model.network import _View

    af, dst = packet_state.wire[0], packet_state.wire[2]
    view = _View(state, device, endpoints)
    fib = view.fib(af)
    entry = fib.lookup(dst) if fib else None
    group = fib.group(entry) if fib and entry else None
    sr_fib = view.fib(6)
    steering_packet = None
    has_steering = False
    if sr_fib and sr_fib.steering:
        steering_packet = _packet_from_token(packet_state.wire)
        has_steering = fw.steering_policy(view, steering_packet) is not None
    if not (
        packet_state.outer
        or packet_state.srh_entries
        or steer is not None
        and packet_state.stage == ORIGINATED
        or has_steering
        or entry
        and (entry.action == fw.SRV6_LOCAL or isinstance(entry.program, PolicyRef))
        or group
        and any(a.encap is not None for a in group.adjacencies)
    ):
        return _egress_edges(state, device, packet_state, view)
    packet = steering_packet or _packet_from_token(packet_state.wire)
    branches: list[tuple[tuple[int, ...], Fraction, int, dict[int, Fraction]]] = [
        ((), Fraction(1), 0, {})
    ]
    """Choices and their share. One of them, at a depth, can stand for several lists
    with the same segments, each with its part of the share."""
    edges: list[_Edge] = []
    drops: list[_Terminal] = []
    together: dict[tuple[int, _PacketState], _Lsp | None] = {}
    while branches:
        choices, share, depth, lists = branches.pop()
        cursor = 0

        observed: list[tuple[int, int]] = []
        bundle: _Bundle | None = None
        lsp = packet_state.lsp

        def select(
            domain, _key, weights, alike=(), /, choices=choices, observed=observed
        ):
            nonlocal cursor, bundle, lsp
            choice = 0
            if len(weights) > 1:
                if cursor == len(choices):
                    grouped = numbered and observed and not packet_state.outer
                    raise _Branch(weights, alike if grouped else ())
                choice = choices[cursor]
                cursor += 1
            # A joint on the way of a long path continues the same LSP.
            if numbered and domain == 'lists' and observed and not packet_state.outer:
                lsp = _Lsp(observed[-1][1], choice, device)
                if len(weights) > 1:
                    bundle = cursor - 1, (device, *observed[-1])
            return choice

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
            groups: dict[int, dict[int, int]] = {}
            for i, weight in enumerate(branch.weights):
                same = branch.alike[i] if branch.alike else i
                groups.setdefault(same, {})[i] = weight
            for i, weights in reversed(groups.items()):
                whole = sum(weights.values())
                if branch.alike:
                    depth = len(choices)
                    lists = {k: Fraction(w, whole) for k, w in weights.items()}
                branches.append(
                    (choices + (i,), share * Fraction(whole, total), depth, lists)
                )
            continue
        applied = tuple(sorted({(device, c, e) for c, e in observed}))

        # The choices, the part and the label of each LSP that goes this way.
        members = [(choices, Fraction(1), lsp)]
        if lists:
            assert lsp is not None
            before, after = choices[:depth], choices[depth + 1 :]
            members = [
                ((*before, i, *after), part, lsp._replace(position=i))
                for i, part in lists.items()
            ]
        if result.edge_id is None:
            reason = (
                fw.DELIVER
                if result.outcome == fw.DELIVER
                else result.reason or fw.NO_ROUTE
            )
            for at, part, _ in members:
                drops.append(_Terminal(reason, share * part, at, applied, bundle))
            continue
        assert result.packet is not None and result.peer is not None
        output = result.packet
        blocked = result.reason if result.outcome == fw.DROP else None
        arriving = output
        if blocked is None:
            arriving = _taken_up(_View(state, result.peer[0], endpoints), output)
        successor = _state_from_packet(arriving, TRANSIT)
        size = frame_size(output)
        if lsp and successor.outer and not apart:
            # LSPs alike take one label, of the first of them.
            label = together.setdefault((result.edge_id, successor), members[0][2])
            successor = successor._replace(lsp=label)
        for at, part, own in members:
            if own and successor.outer and apart:
                successor = successor._replace(lsp=own)
            edges.append(
                _Edge(
                    result.edge_id,
                    result.peer[0],
                    share * part,
                    blocked,
                    size,
                    successor,
                    at,
                    applied,
                    bundle,
                    own,
                )
            )
    if any(edge.bundle is not None for edge in edges):
        edges.sort(key=lambda edge: edge.branch)
        if not apart:
            legs: dict[tuple, int] = {}
            for i, edge in enumerate(edges):
                state_key = edge.packet_state.lsp or edge.packet_state
                key = edge.edge_id, state_key, edge.policies
                if (first := legs.setdefault(key, i)) != i:
                    edges[i] = dataclasses.replace(edge, joins=first)
    return fw.TRANSMIT, entry, edges, drops


_ANY_LSP = _Lsp(-1, -1, '')
"""A label for all LSPs. Routers on the way forward them alike."""


def _labelled(decision: _Decision, lsp: _Lsp) -> _Decision:
    """The decision for one LSP, from that for ``_ANY_LSP``."""
    action, entry, egress, drops = decision
    return (
        action,
        entry,
        [
            dataclasses.replace(
                edge,
                lsp=lsp,
                packet_state=edge.packet_state._replace(lsp=lsp)
                if edge.packet_state.lsp
                else edge.packet_state,
            )
            for edge in egress
        ],
        drops,
    )


def _capacity_units(rate: int | float | Fraction, q: Fraction) -> int:
    """Whole units of *q* that a capacity holds: floats read exactly, rounded down."""
    num, den = rate.as_integer_ratio()
    return (num * q.denominator) // (den * q.numerator)


def _offer_units(rate: int | float | Fraction, q: Fraction) -> int:
    """Whole units of *q* needed to send a rate: floats read exactly, rounded up."""
    num, den = rate.as_integer_ratio()
    return -(-(num * q.denominator) // (den * q.numerator))


_Numbers = dict[tuple[str, int, int], tuple[int, int]]
"""The first unit and the count that a demand sends into each policy."""


def _split_legs(
    units: int,
    egress: list[_Edge],
    drops: list[_Terminal],
    numbering: _Numbering | None = None,
) -> list[int]:
    """Apply the split to each installed group, including nested bundle choices."""
    if len(egress) + len(drops) == 1:
        return [units]
    branches = [leg.branch for leg in egress] + [drop.branch for drop in drops]
    weights = [leg.fraction for leg in egress] + [drop.fraction for drop in drops]
    if not any(branches):
        hops = ordered_hops(
            (edge.peer, edge.edge_id, i) for i, edge in enumerate(egress)
        )
        indices = [i for _, _, i in hops]
        indices.extend(range(len(egress), len(weights)))
        ordered = highest_averages(units, [weights[i] for i in indices])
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
            first = indices[0]
            bundle = (
                egress[first] if first < len(egress) else drops[first - len(egress)]
            ).bundle
            if numbering is not None and bundle is not None and bundle[0] == depth:
                start = numbering.first.get(bundle[1], 0)
                counts = numbering.share(start, count, len(groups))
            else:
                shares = [
                    sum((weights[i] for i in group), Fraction(0)) for group in groups
                ]
                counts = highest_averages(count, shares)
            for group, n in zip(groups, counts, strict=True):
                allocate(group, n, depth + 1)

    allocate(sorted(range(len(weights)), key=branches.__getitem__), units, 0)
    return amounts


_Pool = tuple[int, _Entry | None]
_History = tuple[_Entry, tuple[int, ...]]
_Passage = Callable[[_Pool, _History, int, int], int]
_LOOP_WALKS = 1024


class _LoopDivision(Exception):
    """The next passing count that the search must choose."""

    def __init__(self, counts: range) -> None:
        self.counts = counts


def _one_loop_passage(
    plan: _Plan,
    pool: _Pool,
    upper: dict[_History, int],
    allowances: _Limits,
    numbering: _Numbering | None,
) -> bool:
    """Prove that each allowed count makes the same contribution per unit."""
    limit = allowances[pool[0]][pool[1]]
    if any(leg.policies for _, _, legs, _ in plan.decisions for leg in legs) or any(
        drop.policies for _, _, _, drops in plan.decisions for drop in drops
    ):
        return False

    def suffix(history: _History, offered: int) -> tuple | None:
        entry, trail = history
        component = plan.component_of[entry[0]]
        seen = set(trail)
        most = min(offered, limit)
        hops = []
        while True:
            vertex, leg = entry
            edge = plan.decisions[vertex][2][leg]
            target = plan.successors[vertex][leg]
            if hops and edge.edge_id in allowances:
                return None
            hops.append(entry)
            if target < 0 or target in seen or plan.component_of[target] != component:
                return tuple(hops), target in seen
            seen.add(target)
            _, _, legs, drops = plan.decisions[target]
            if not legs:
                return tuple(hops), False
            counts = _split_legs(most, legs, drops, numbering)
            if plan.joined:
                for i, outgoing in enumerate(legs):
                    if outgoing.joins is not None:
                        counts[outgoing.joins] += counts[i]
                        counts[i] = 0
            active = [i for i, count in enumerate(counts) if count]
            if len(active) != 1:
                return None
            (leg,) = active
            if leg >= len(legs):
                return tuple(hops), False
            entry = target, leg

    passages = {suffix(history, offered) for history, offered in upper.items()}
    return len(passages) == 1 and None not in passages


def _check_loop_divisions(
    plan: _Plan,
    sources: dict[str, Fraction],
    units: int,
    allowances: _Limits,
    demand_id: str,
    numbering: _Numbering | None,
) -> None:
    """Compare every work-conserving division of the settled capacity shares.

    Counts at a finite history are monotone in the count admitted at its
    parent with the weighted splitter. Walking without capacity losses
    bounds how much each history can bring. A search can reserve some of an
    allowance for later histories, but a completed walk may only leave an
    allowance unused if it passed everything that arrived.
    """
    touched: dict[_Pool, list[int]] = {}

    def record(pool: _Pool, history: _History, offered: int, left: int) -> int:
        passing = min(offered, left)
        counts = touched.setdefault(pool, [0, 0, 0])
        counts[0] += 1
        counts[1] += offered - passing
        if history[1]:
            counts[2] = history[0][0] + 1
        return passing

    def walk(passage: _Passage) -> ClassResult:
        return walk_class(
            plan,
            sources,
            units=units,
            allowances=allowances,
            numbering=numbering,
            passage=passage,
        )

    first = walk(record)
    router = next(
        (v for paths, lost, v in touched.values() if paths > 1 and lost and v),
        0,
    )
    if not router:
        # A first increase on any history must have had unused offer there
        # and a competing history that took the allowance in this walk.
        return

    upper: dict[_Pool, dict[_History, int]] = {}

    def unconstrained(pool: _Pool, history: _History, offered: int, left: int) -> int:
        upper.setdefault(pool, {})[history] = offered
        return offered

    walk(unconstrained)
    possible = {
        pool: sum(counts.values())
        for pool, counts in upper.items()
        if len(counts) > 1
        and any(trail for _, trail in counts)
        and sum(counts.values()) > allowances[pool[0]][pool[1]]
    }
    if not possible:
        return
    if len(possible) == 1:
        (pool,) = possible
        if _one_loop_passage(plan, pool, upper[pool], allowances, numbering):
            return
    device = plan.vertices[router - 1][0]

    def outcome(result: ClassResult) -> tuple:
        # Frame sizes matter to wire loads even when the payload counts agree.
        frames: dict[tuple[int, int], tuple[_Amount, _Amount]] = {}
        for edge, size, offered, carried, _ in result.transmissions:
            sent, received = frames.get((edge, size), (0, 0))
            frames[edge, size] = sent + offered, received + carried
        return result.delivered, result.drops, result.policy_outcomes, frames

    expected = outcome(first)
    pending: list[tuple[int, ...]] = [()]
    walks = 0

    def divide(pool: _Pool, history: _History, offered: int, left: int) -> int:
        most = min(offered, left)
        if pool not in possible:
            return most
        asked[pool] = asked.get(pool, 0) + offered
        later = remaining[pool] - upper[pool][history]
        remaining[pool] = later
        least = min(offered, max(0, left - later))
        count = most
        if least < most:
            count = next(choices, -1)
            if count < 0:
                raise _LoopDivision(range(least, most + 1))
            prefix.append(count)
        passed[pool] = passed.get(pool, 0) + count
        return count

    while pending:
        choices = iter(pending.pop())
        prefix = []
        remaining = dict(possible)
        asked: dict[_Pool, int] = {}
        passed: dict[_Pool, int] = {}
        walks += 1
        try:
            result = walk(divide)
        except _LoopDivision as choice:
            alternatives = choice.counts.stop - choice.counts.start
            if walks + len(pending) + alternatives > _LOOP_WALKS:
                raise AmbiguousLoopShares(
                    device, demand_id, budget=_LOOP_WALKS
                ) from None
            pending.extend((*prefix, count) for count in choice.counts)
            continue
        if any(
            passed[pool] != min(count, allowances[pool[0]][pool[1]])
            for pool, count in asked.items()
        ):
            continue
        if outcome(result) != expected:
            raise AmbiguousLoopShares(device, demand_id)


def _edge_loc(edge_id: int) -> str:
    """Drop location for a directed edge; device names cannot contain ``:``."""
    return f'edge:{edge_id}'


def edge_of_location(where: str) -> int | None:
    """Edge id of a drop location, or ``None`` for a device location."""
    return int(where[5:]) if where.startswith('edge:') else None


_Key = TypeVar('_Key')


def _accumulate(totals: dict[_Key, _Amount], key: _Key, share: _Amount) -> None:
    """Most directions see just one share. Add only where paths meet."""
    prior = totals.get(key)
    totals[key] = share if prior is None else prior + share


def _part(share: _Amount, part: _Amount, whole: _Amount) -> _Amount:
    """The exact ``share * part / whole``, a whole number if it is one."""
    if part == whole:
        return share
    product = share * part
    if isinstance(product, int) and isinstance(whole, int):
        quotient, rest = divmod(product, whole)
        return Fraction(product, whole) if rest else quotient
    return Fraction(product) / whole


def _policy_shares(
    shares: _Shares, part: _Amount, whole: _Amount, applied: _Policies = ()
) -> _Shares:
    """The shares of a *part* that leaves a *whole*, after the policies *applied*.

    Traffic that has met is alike, so each part of it has the same mixture.
    """
    if not applied:
        if not shares or part == whole:
            return shares
        return {past: _part(share, part, whole) for past, share in shares.items()}
    if not shares:
        return {tuple(sorted({*applied})): part}
    scaled = {past: _part(share, part, whole) for past, share in shares.items()}
    result: _Shares = {}
    untouched = part - sum(scaled.values())
    for past, share in (*scaled.items(), ((), untouched)):
        if share:
            _accumulate(result, tuple(sorted({*past, *applied})), share)
    return result


def _plan(
    state: NetworkState,
    initial: _PacketState,
    sources: Iterable[str],
    expanded: dict[_Vertex, _Decision],
    *,
    steer: PolicyRef | None,
    endpoints: FlowEndpoints | None,
    numbered: bool,
    apart: bool,
) -> _Plan:
    """Follow every decision from the sources. ``expanded`` keeps them for other plans."""
    found: dict[_Vertex, _Decision] = {}
    after: dict[_Vertex, list[_Vertex]] = {}
    frontier = [(device, initial) for device in sorted(sources)]
    starts = list(frontier)
    while frontier:
        v = frontier.pop()
        if v in found or v[0] not in state.devices:
            continue
        decision = expanded.get(v)
        if decision is None:
            device, packet = v
            alike = (device, packet._replace(lsp=_ANY_LSP)) if packet.lsp else v
            decision = expanded.get(alike)
            if decision is None:
                decision = expanded[alike] = _forward_edges(
                    state,
                    *alike,
                    steer=steer,
                    endpoints=endpoints,
                    numbered=numbered,
                    apart=apart,
                )
            if packet.lsp:
                decision = expanded[v] = _labelled(decision, packet.lsp)
        found[v] = decision
        after[v] = sorted(
            {(e.peer, e.packet_state) for e in decision[2] if e.blocked is None}
        )
        frontier.extend(n for n in after[v] if n not in found)
    vertices = tuple(sorted(found))
    number = {v: i for i, v in enumerate(vertices)}
    components = components_of(list(vertices), after)
    component_of = [0] * len(vertices)
    ordered = []
    for i, component in enumerate(reversed(components)):
        for v in component:
            component_of[number[v]] = i
        again = len(component) > 1 or component[0] in after[component[0]]
        ordered.append((tuple(number[v] for v in component), again))
    return _Plan(
        vertices,
        tuple(found[v] for v in vertices),
        tuple(
            tuple(
                -1
                if e.blocked is not None
                else number.get((e.peer, e.packet_state), -1)
                for e in found[v][2]
            )
            for v in vertices
        ),
        tuple(ordered),
        tuple(component_of),
        {v[0]: number[v] for v in starts if v in number},
        tuple(sorted({device for device, _ in vertices})),
        any(
            len(decision[2]) + len(decision[3]) > 1
            for (_, packet), decision in found.items()
            if packet.lsp
        ),
        tuple(packet.lsp for _, packet in vertices),
        not apart,
        {},
    )


def _each_lsp(plan: _Plan) -> _Plan | None:
    """The plan with a way for each LSP, from one that joins those with the same segments.

    None if traffic can meet a router again or a router on the way splits an LSP.
    """
    if plan.splits_lsps or any(again for _, again in plan.components):
        return None
    vertices, decisions = list(plan.vertices), list(plan.decisions)
    successors, lsps = list(plan.successors), list(plan.lsps)
    copies: dict[int, list[int]] = defaultdict(list)
    known: dict[tuple[int, _Lsp | None], int] = {}

    def way(vertex: int, lsp: _Lsp | None) -> int:
        """The first vertex on the way of an LSP that so far went with another."""
        first = last = -1
        while vertex >= 0 and plan.lsps[vertex]:
            number = known.get((vertex, lsp))
            if number is None:
                number = known[vertex, lsp] = len(vertices)
                copies[vertex].append(number)
                vertices.append(plan.vertices[vertex])
                decisions.append(plan.decisions[vertex])
                successors.append(plan.successors[vertex])
                lsps.append(lsp)
            if last >= 0 and successors[last]:
                successors[last] = (number,)
            first, last = (number if first < 0 else first), number
            vertex = plan.successors[vertex][0] if plan.successors[vertex] else -1
        return vertex if first < 0 else first

    for v, decision in enumerate(plan.decisions):
        if any(edge.joins is not None for edge in decision[2]):
            successors[v] = tuple(
                after if edge.joins is None or after < 0 else way(after, edge.lsp)
                for edge, after in zip(decision[2], plan.successors[v], strict=True)
            )
    components = []
    component_of = [0] * len(vertices)
    for component, again in plan.components:
        for v in (*component, *copies[component[0]]):
            component_of[v] = len(components)
            components.append(((v,), again))
    return plan._replace(
        vertices=tuple(vertices),
        decisions=tuple(decisions),
        successors=tuple(successors),
        components=tuple(components),
        component_of=tuple(component_of),
        lsps=tuple(lsps),
        joined=False,
        order={},
    )


def walk_class(
    plan: _Plan,
    sources: dict[str, Fraction],
    *,
    units: int | None = None,
    allowances: _Limits | None = None,
    cuts: Container[int] = (),
    numbering: _Numbering | None = None,
    passage: _Passage | None = None,
) -> ClassResult:
    """Walk one class, propagating original payload fractions (packet rate).

    With ``units`` from a single source, all numbers of the result are counts of
    them. ``allowances`` gives the passing units of a claim's entries on binding
    directions. Two tunnels over one edge are two entries. On an edge in ``cuts``
    the allowance goes on whatever arrives, and what arrives is only counted.
    Components run in topological order. In a cycle, split each history by
    the forwarding weights and count the hop that revisits a vertex as lost.
    """
    vertices, whole = plan.vertices, units is not None
    zero: _Amount = 0 if whole else Fraction(0)
    joins = whole and plan.joined
    inflow: dict[int, _Amount] = {
        plan.starts[source]: units if units is not None else share
        for source, share in sources.items()
        if source in plan.starts
    }
    inflow_shares: dict[int, _Shares] = {}
    edges: dict[int, _Amount] = {}
    carried: dict[int, _Amount] = {}
    transmissions: list[_Transmission] = []
    policy_outcomes: dict[tuple[str, int, int, str, str], _Amount] = {}

    def observe(shares: _Shares, reason: str, where: str) -> None:
        for policies, part in shares.items():
            for policy in policies:
                _accumulate(policy_outcomes, (*policy, reason, where), part)

    delivered = zero
    drops: dict[tuple[str, str], _Amount] = {}
    remaining = {edge: dict(entries) for edge, entries in (allowances or {}).items()}
    for edge, entries in remaining.items():
        for entry, passing in entries.items() if edge in cuts else ():
            assert entry is not None
            successor = plan.successors[entry[0]][entry[1]]
            inflow[successor] = inflow.get(successor, 0) + passing
    # History cannot matter after leaving a component. The acyclic path
    # merges all arrivals before splitting and need not track a path.
    for ci, (component, again) in enumerate(plan.components):
        work: list[tuple[int, _Amount, tuple[int, ...], _Shares]] = [
            (v, q, (v,) if again else (), inflow_shares.get(v, {}))
            for v in reversed(component)
            if (q := inflow.get(v, zero))
        ]
        while work:
            v, q, trail, shares = work.pop()
            action, _, egress, node_drops = plan.decisions[v]
            device = vertices[v][0]
            if action == fw.DELIVER:
                delivered += q
                observe(shares, fw.DELIVER, device)
                continue
            leg_shares: list[_Amount]
            local_shares: list[_Amount]
            if len(egress) == 1 and not node_drops:
                leg_shares, local_shares = [q], []
            elif not isinstance(q, int):
                leg_shares = [q * e.fraction for e in egress]
                local_shares = [q * d.fraction for d in node_drops]
            else:
                counts = _split_legs(q, egress, node_drops, numbering)
                leg_shares = [*counts[: len(egress)]]
                local_shares = [*counts[len(egress) :]]
            for terminal, share in zip(node_drops, local_shares, strict=True):
                if not share:
                    continue
                observe(
                    _policy_shares(shares, share, q, terminal.policies),
                    terminal.reason,
                    device,
                )
                if terminal.reason == fw.DELIVER:
                    delivered += share
                else:
                    _accumulate(drops, (terminal.reason, device), share)
            if action == fw.DROP:
                continue
            # Shares stay apart, to show whether each LSP has whole units.
            for leg, e in enumerate(egress if joins and len(egress) > 1 else ()):
                if e.joins is not None:
                    leg_shares[e.joins] += leg_shares[leg]
                    leg_shares[leg] = zero
            for leg, (e, share) in enumerate(zip(egress, leg_shares, strict=True)):
                if not share:
                    continue
                entry, edge = (v, leg), e.edge_id
                edges[edge] = edges.get(edge, 0) + share
                sent = shares
                if e.policies or shares and share != q:
                    sent = _policy_shares(shares, share, q, e.policies)
                if e.blocked is not None:
                    where = _edge_loc(edge)
                    _accumulate(drops, (e.blocked, where), share)
                    observe(sent, e.blocked, where)
                    transmissions.append(_Transmission(edge, e.frame_size, share, zero))
                    continue
                if edge in cuts:
                    observe(sent, fw.CONGESTION, _edge_loc(edge))
                    transmissions.append(
                        _Transmission(edge, e.frame_size, share, zero, entry)
                    )
                    continue
                passing = share
                successor = plan.successors[v][leg]
                left = remaining.get(edge)
                if left is not None:
                    row = entry if entry in left else None
                    if row in left:
                        assert isinstance(share, int)
                        passing = (
                            min(share, left[row])
                            if passage is None
                            else passage((edge, row), (entry, trail), share, left[row])
                        )
                        left[row] -= passing
                        if passing < share:
                            excess, where = share - passing, _edge_loc(edge)
                            _accumulate(drops, (fw.CONGESTION, where), excess)
                            observe(
                                _policy_shares(sent, excess, share),
                                fw.CONGESTION,
                                where,
                            )
                carried[edge] = carried.get(edge, 0) + passing
                transmissions.append(
                    _Transmission(edge, e.frame_size, share, passing, entry)
                )
                if not passing:
                    continue
                if passing < share:
                    sent = _policy_shares(sent, passing, share)
                if successor in trail:
                    where = _edge_loc(edge)
                    _accumulate(drops, (fw.LOOP, where), passing)
                    observe(sent, fw.LOOP, where)
                elif again and successor >= 0 and plan.component_of[successor] == ci:
                    work.append((successor, passing, (*trail, successor), sent))
                else:
                    inflow[successor] = inflow.get(successor, 0) + passing
                    if sent:
                        met = inflow_shares.get(successor)
                        if met is None:
                            inflow_shares[successor] = dict(sent)
                        else:
                            for past, part in sent.items():
                                _accumulate(met, past, part)
    return ClassResult(
        tuple(sorted(edges.items())),
        tuple(sorted(carried.items())),
        delivered,
        tuple(sorted((r, w, f) for (r, w), f in drops.items())),
        plan.visited,
        tuple(sorted(sources.items())),
        policy_outcomes=tuple(
            (*key, value) for key, value in sorted(policy_outcomes.items())
        ),
        transmissions=tuple(transmissions),
    )


@record
class DepToken:
    """What a class walk depends on at one device, as references compared
    by identity: the device's config, interfaces and FIBs,
    and per link the link node, peer device config, physical port and its
    logical L3 owner. The walk reads these for availability and link-local
    address ownership. Nothing is copied."""

    config: Any
    interfaces: Any
    fibs: Any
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
        revisit = fw.Revisit()
        while not revisit((current, ingress, packet)):
            view = views(current)
            observed: list[tuple[int, int]] | None = (
                [] if policy_outcomes is not None else None
            )
            if frame is None:
                res = fw.forward_ip(
                    view,
                    packet,
                    None,
                    ORIGINATED,
                    policy=demand.steer,
                    policies=observed,
                )
            else:
                assert ingress is not None
                res = fw.receive_frame(view, ingress, frame, policies=observed)
            history.update((current, c, e) for c, e in observed or ())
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
    whole: int,
) -> tuple[dict[int, float], dict[int, float]]:
    """Scale each transmission's packet rate by its own frame length.

    The numbers of the result are parts of ``whole``. When all transmissions have
    the same framing, aggregate the exact numbers first, so plain-IP results keep
    their exact floating-point values.
    """
    frames = {t.frame_size for t in result.transmissions}
    if len(frames) == 1:
        wire = frames.pop() / payload_size
        return (
            {e: float(fr / whole) * rate * wire for e, fr in result.edges},
            {e: float(fr / whole) * rate * wire for e, fr in result.carried},
        )
    offered: dict[int, float] = defaultdict(float)
    carried: dict[int, float] = defaultdict(float)
    for t in result.transmissions:
        wire = t.frame_size / payload_size
        offered[t.edge_id] += float(t.offered / whole) * rate * wire
        carried[t.edge_id] += float(t.carried / whole) * rate * wire
    return offered, carried


@dataclass(slots=True, eq=False)
class _FlowUnits:
    """The whole units of a demand in one trial of sharing."""

    offered: dict[int, int]
    carried: dict[int, int]
    delivered: int
    drops: dict[tuple[str, str], int]
    walk: ClassResult | SourceResult | None = None
    scale: int = 1
    """Multiplied by this, the numbers of the walk are units."""
    apart: bool = False
    """Whether the walk kept LSPs with the same segments apart."""
    wire: tuple[dict[int, float], dict[int, float]] = ({}, {})
    policies: tuple = ()
    """The wire rates and the outcomes by policy of a walk of microflows."""
    _sent: dict[int, dict[_Entry, int]] | None = None

    def sent(self, edge: int) -> dict[_Entry, int]:
        """The units that each entry offers to an edge."""
        if self._sent is None:
            self._sent = {}
            for t in self.walk.transmissions if self.walk is not None else ():
                if t.entry is not None:
                    row = self._sent.setdefault(t.edge_id, {})
                    row[t.entry] = row.get(t.entry, 0) + int(t.offered * self.scale)
        return self._sent.get(edge, {})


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


def _steps(plan: _Plan, transmissions: Iterable[_Transmission]) -> Walk[int, int]:
    """What `loss_groups` reads of the walk of a demand."""
    return Walk(
        frozenset(plan.starts.values()),
        tuple(
            Step(
                t.entry[0],
                successor if successor >= 0 else None,
                t.edge_id,
                int(t.offered),
            )
            for t in transmissions
            if t.entry is not None
            for successor in (plan.successors[t.entry[0]][t.entry[1]],)
        ),
        plan.component_of,
    )


def _shared_order(
    plan: _Plan, entries: tuple[_Entry, ...]
) -> tuple[_Entry, ...] | None:
    """The entries of an edge as they share it, or None if one feeds another."""
    if entries not in plan.order:
        # A packet state holds SIDs, whose values follow the order of a router's
        # ports, so the order goes by the names of the routers ahead.
        plan.order[entries] = (
            None
            if _in_series(plan, entries)
            else tuple(sorted(entries, key=partial(_way, plan)))
        )
    return plan.order[entries]


def _in_series(plan: _Plan, entries: tuple[_Entry, ...]) -> bool:
    """Whether traffic of one entry comes to another one later on its way."""
    others = {vertex for vertex, _ in entries}
    work = [plan.successors[vertex][leg] for vertex, leg in entries]
    seen: set[int] = set()
    while work:
        vertex = work.pop()
        if vertex < 0 or vertex in seen:
            continue
        if vertex in others:
            return True
        seen.add(vertex)
        work += plan.successors[vertex]
    return False


def _comes_back(plan: _Plan, entry: _Entry) -> bool:
    """Whether an entry leads to a router that traffic can meet again from there."""
    vertex, leg = entry
    successor = plan.successors[vertex][leg]
    return successor >= 0 and plan.component_of[successor] == plan.component_of[vertex]


def _way(plan: _Plan, entry: _Entry) -> tuple:
    """The key by which entries of a claim share an edge."""

    def advance(vertex: int, leg: int) -> tuple[str, int, int | None]:
        edge = plan.decisions[vertex][2][leg]
        successor = plan.successors[vertex][leg]
        return edge.peer, edge.edge_id, successor if successor >= 0 else None

    vertex, leg = entry
    lsp = plan.lsps[vertex] or plan.decisions[vertex][2][leg].lsp
    order = entry_order(
        vertex,
        leg,
        advance,
        lambda after: range(len(plan.successors[after])),
        lsp=() if lsp is None else (lsp.tail, lsp.position),
        transit=plan.vertices[vertex][1].outer,
    )
    return order, '' if lsp is None else lsp.head


def _integral(walk: ClassResult | SourceResult, units: int) -> bool:
    # Each leg must be exact, not merely the sum over its physical direction.
    return all(units % t.offered.denominator == 0 for t in walk.transmissions) and all(
        units % share.denominator == 0 for _, _, share in walk.drops
    )


_InstalledColumns = tuple[list[int], list[int], list[int], list[int], list[int]]
_InstalledBranch = tuple[int, int, int, int, int, int]
_InstalledReplay = Callable[
    [list[int], list[_InstalledColumns], list[tuple[int, int, int, int]]],
    tuple[tuple[int, ...], tuple[tuple[int, tuple[_InstalledBranch, ...]], ...]],
]


@cache
def _native_replay() -> tuple[_InstalledReplay, type[Exception]] | None:
    """Standalone Sim and older Core versions can use the Python solver."""
    try:
        core = import_module('netgraph_core')
    except ModuleNotFoundError as ex:
        if ex.name != 'netgraph_core':
            raise
        return None
    if hasattr(core, 'replay_installed'):
        return core.replay_installed, core.ForwardingConvergenceError
    return None


class _InstalledTable(NamedTuple):
    columns: _InstalledColumns
    starts: dict[str, int]
    frames: list[tuple[int, int]]
    devices: list[str]
    reasons: list[str]


def _installed_table(plan: _Plan) -> _InstalledTable | None:
    """Translate equal-split acyclic FIB decisions into Core's numeric columns."""
    if any(again for _, again in plan.components):
        return None
    order = [v for component, _ in plan.components for v in component]
    positions = {v: i for i, v in enumerate(order)}
    devices: list[str] = []
    device_ids: dict[str, int] = {}
    reasons = ['']
    reason_ids: dict[str, int] = {}
    nodes: list[int] = []
    offsets = [0]
    edges: list[int] = []
    successors: list[int] = []
    codes: list[int] = []
    frames: list[tuple[int, int]] = []
    live: set[int] = set()

    def code(reason: str) -> int:
        if reason not in reason_ids:
            reason_ids[reason] = len(reasons)
            reasons.append(reason)
        return reason_ids[reason]

    for v in order:
        device = plan.vertices[v][0]
        if device not in device_ids:
            device_ids[device] = len(devices)
            devices.append(device)
        nodes.append(device_ids[device])
        action, _, legs, local = plan.decisions[v]
        if action != fw.DELIVER:
            if (
                len({leg.fraction for leg in legs} | {drop.fraction for drop in local})
                != 1
                or any(
                    leg.policies or leg.bundle or leg.joins is not None or leg.lsp
                    for leg in legs
                )
                or any(
                    drop.policies or drop.bundle or drop.reason == fw.DELIVER
                    for drop in local
                )
                or action == fw.DROP
                and legs
            ):
                return None
            paths = [leg.branch for leg in legs] + [drop.branch for drop in local]
            if any(paths):
                if (
                    not all(paths)
                    or len(set(paths)) != len(paths)
                    or sum(
                        len({p[i : i + 1] for p in paths}) > 1
                        for i in range(max(map(len, paths)))
                    )
                    > 1
                ):
                    return None
                slots = sorted(range(len(paths)), key=paths.__getitem__)
            else:
                slots = [
                    i
                    for _, _, i in ordered_hops(
                        (leg.peer, leg.edge_id, i) for i, leg in enumerate(legs)
                    )
                ]
                slots.extend(range(len(legs), len(paths)))
            for slot in slots:
                if slot >= len(legs):
                    edge, successor, reason, frame = (
                        -1,
                        -1,
                        code(local[slot - len(legs)].reason),
                        0,
                    )
                else:
                    leg = legs[slot]
                    edge, frame = leg.edge_id, leg.frame_size
                    successor = plan.successors[v][slot]
                    if leg.blocked is None:
                        if successor < 0 or edge in live:
                            return None
                        live.add(edge)
                        successor, reason = positions[successor], 0
                    else:
                        successor, reason = -1, code(leg.blocked)
                edges.append(edge)
                successors.append(successor)
                codes.append(reason)
                # Reconstruct the traversal order for floating-point wire rates.
                frames.append((offsets[-1] + slot, frame))
        offsets.append(len(edges))
    return _InstalledTable(
        (nodes, offsets, edges, successors, codes),
        {name: positions[v] for name, v in plan.starts.items()},
        frames,
        devices,
        reasons,
    )


def _installed_losses(
    members: list[Demand],
    capacities: list[int],
    sizes: dict[str, int],
    plan_for: Callable[[Demand], _Plan],
) -> dict[str, _FlowUnits] | None:
    native = _native_replay()
    if native is None or any(d.mode != FLUID or d.steer is not None for d in members):
        return None
    # Sim also supports larger integer quantizations through its Python solver.
    if (
        max(capacities, default=0) >= 1 << 62
        or max(sizes[d.id] for d in members) >= 1 << 62
    ):
        return None

    tables: list[_InstalledTable] = []
    keys: dict[int, int] = {}
    demands: list[tuple[int, int, int, int]] = []
    for d in members:
        plan = plan_for(d)
        key = id(plan)
        if key not in keys:
            table = _installed_table(plan)
            if table is None:
                return None
            keys[key] = len(tables)
            tables.append(table)
        table = tables[keys[key]]
        source = table.starts.get(d.source)
        if source is None:
            return None
        demands.append((keys[key], source, 0, sizes[d.id]))

    replay, convergence_error = native
    try:
        _, deliveries = replay(capacities, [table.columns for table in tables], demands)
    except convergence_error:
        # Keep Sim's convergence diagnostics and its final full-load pass.
        return None
    if len(deliveries) != len(demands):
        raise RuntimeError(
            f'replay_installed returned {len(deliveries)} delivery rows, expected {len(demands)}'
        )
    results: dict[str, _FlowUnits] = {}
    for d, (program, _, _, _), (delivered, branches) in zip(
        members, demands, deliveries, strict=True
    ):
        table = tables[program]
        offered: dict[int, int] = defaultdict(int)
        carried: dict[int, int] = defaultdict(int)
        drops: dict[tuple[str, str], int] = defaultdict(int)
        transmissions: list[tuple[int, _Transmission]] = []
        for slot, edge, device, reason, seen, passing in branches:
            if edge >= 0:
                offered[edge] += seen
                if reason == 0:
                    carried[edge] += passing
                rank, frame = table.frames[slot]
                transmissions.append((rank, _Transmission(edge, frame, seen, passing)))
            if passing < seen:
                where = _edge_loc(edge) if edge >= 0 else table.devices[device]
                name = table.reasons[reason] if reason else fw.CONGESTION
                drops[name, where] += seen - passing
        walk = SourceResult(
            tuple(sorted(offered.items())),
            tuple(sorted(carried.items())),
            delivered,
            (),
            transmissions=tuple(t for _, t in sorted(transmissions)),
        )
        results[d.id] = _FlowUnits(offered, carried, delivered, drops, walk)
    return results


def derive_placement(
    state: NetworkState,
    admission: Admission = 'none',
    *,
    q: Fraction | float | int = 1,
    lsp_units: LspUnits | None = None,
) -> NetworkState:
    """Place every claim on the installed forwarding in the current case.

    With ``lsp_units``, the units of all demands that enter a policy are numbered
    in the order of the demands, and the function shares them among its lists.
    The list of each numbered unit is fixed as more units enter the bundle.
    Without this function each demand splits by the weights of the lists.
    """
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

    inputs = _Inputs(
        sizes, state.demands, state.routing_domains, state.srv6_consumers, lsp_units
    )
    if (
        previous is not None
        and previous.inputs is not None
        and previous.inputs.same(inputs)
        and (previous.admission, previous.q) == (admission, quantum)
        and previous.capacity == FloatArray.from_iterable(caps)
        and previous.edge_links == PMap(sorted(edge_links.items()))
        # Tokens cover the walks of classes, not those of microflows.
        and all(d.mode == FLUID for d in active)
        and all(
            device in state.devices and token.same(dep_token(state, device))
            for device, token in previous.deps.items()
        )
    ):
        return state

    expanded: dict[tuple, dict[_Vertex, _Decision]] = {}
    """By class, and whether LSPs with the same segments are apart."""
    plans: dict[tuple, _Plan] = {}
    supports: dict[tuple, dict[str, SourceResult]] = {}

    def plan_of(d: Demand, sources: Iterable[str], apart: bool = False) -> _Plan:
        key = class_key(d), apart
        plan = plans.get((key, *sources))
        if plan is None and apart:
            plan = _each_lsp(plan_of(d, sources))
            if plan is not None:
                plans[(key, *sources)] = plan
        if plan is None:
            template = d.template or PacketTemplate(
                d.af, 0, d.dst, payload_size=d.payload_size, dscp=d.dscp
            )
            # The only origin-specific FLUID action is the demand override: TTL is
            # excluded, and ingress steering runs at both origin and transit.
            # All sources of a class share one header identity, so a common tail
            # is expanded once rather than once per source loopback address.
            plan = plans[(key, *sources)] = _plan(
                state,
                _state_from_packet(
                    template.to_packet(), ORIGINATED if d.steer is not None else TRANSIT
                ),
                sources,
                expanded.setdefault(key, {}),
                steer=d.steer,
                endpoints=d.endpoints if scoped else None,
                numbered=lsp_units is not None,
                apart=apart,
            )
        return plan

    def walk(d: Demand, sources: dict[str, Fraction]) -> ClassResult:
        return walk_class(plan_of(d, sources), sources)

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
        apart = bool(numbers[d.id])
        if apart and not trial[d.id].apart:
            first = {policy: start for policy, (start, _) in numbers[d.id].items()}
            trial[d.id] = rates(d, {}, first, apart=True)
        sent = trial[d.id].sent(edge)
        if len(sent) < 2:
            return {None: passing}
        entries = _shared_order(plan_of(d, (d.source,), apart), tuple(sorted(sent)))
        if entries is None:
            return {None: passing}
        shares = highest_averages(passing, [sent[entry] for entry in entries])
        return dict(zip(entries, shares, strict=True))

    def rates(
        d: Demand,
        limits: _Limits,
        first: Mapping[tuple[str, int, int], int],
        *,
        apart: bool = False,
        whole: bool = False,
    ) -> _FlowUnits:
        count = sizes[d.id]
        if d.mode == HASH:
            wire: tuple[dict[int, float], dict[int, float]] = ({}, {})
            outcomes = {} if state.srv6_consumers or d.steer is not None else None
            caps = [float('inf')] * n if limits else None
            if caps is not None:
                for e, entries in limits.items():
                    caps[e] = sum(entries.values())
            from netlab_sim._model.network import _View

            endpoints = d.endpoints if scoped else None
            o, c, dv, dr = walk_hash(
                state,
                d,
                partial(_View, state, endpoints=endpoints),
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
                wire=wire,
                policies=tuple(
                    (*k, v * factor) for k, v in sorted((outcomes or {}).items())
                ),
            )
        key = class_key(d)
        result: ClassResult | SourceResult = supports[key].get(d.source) or classes[key]
        scale = count
        # Continuous fractions are the exact discrete result only when no
        # operation needs a remainder and no unit has path history in a cycle.
        if (
            limits
            or apart
            or whole
            or any(reason == fw.LOOP for reason, _, _ in result.drops)
            or not _integral(result, count)
        ):
            # Limits hold for the entries of single LSPs, and a router on the way
            # that splits an LSP rounds the units of each one.
            apart = (
                apart
                or bool(limits)
                and bool(numbers[d.id])
                or plan_of(d, (d.source,)).splits_lsps
            )
            scale = 1
            result = walk_class(
                plan_of(d, (d.source,), apart),
                {d.source: Fraction(1)},
                units=count,
                allowances=limits,
                cuts=ring,
                numbering=None if lsp_units is None else _Numbering(lsp_units, first),
            )
        return _FlowUnits(
            {e: int(fr * scale) for e, fr in result.edges},
            {e: int(fr * scale) for e, fr in result.carried},
            int(result.delivered * scale),
            {(r, w): int(fr * scale) for r, w, fr in result.drops},
            result,
            scale,
            apart,
        )

    def renew(
        members: list[Demand],
        trial: dict[str, _FlowUnits],
        numbers: dict[str, _Numbers],
        reductions: dict[str, _Limits],
        limits: dict[str, _Limits],
    ) -> None:
        """Walk the demands whose limits or numbers have changed, in order."""
        first: dict[tuple[str, int, int], int] = {}
        for d in members:
            new = limits.get(d.id, {})
            if (
                d.id not in trial
                or new != reductions.get(d.id, {})
                or any(
                    first.get(policy, 0) != start
                    for policy, (start, _) in numbers[d.id].items()
                )
            ):
                trial[d.id] = rates(d, new, first)
                entered: dict[tuple[str, int, int], _Amount] = {}
                flow = trial[d.id]
                if lsp_units is not None and flow.walk is not None:
                    for device, color, endpoint, *_, share in flow.walk.policy_outcomes:
                        _accumulate(entered, (device, color, endpoint), share)
                numbers[d.id] = {
                    policy: (first.get(policy, 0), int(share * flow.scale))
                    for policy, share in entered.items()
                }
            for policy, (start, count) in numbers[d.id].items():
                first[policy] = start + count

    def asked_of(name: str) -> dict[int, int]:
        """The units that a demand brings to each edge that can carry them."""
        result = trial[name]
        asked = dict(result.offered)
        for (reason, where), amount in result.drops.items():
            # A physically unusable leg is path loss, not a capacity claim.
            if reason not in (fw.CONGESTION, fw.LOOP):
                edge = edge_of_location(where)
                if edge is not None:
                    asked[edge] -= amount
        return asked

    def arrivals() -> dict[int, int]:
        totals: dict[int, int] = {}
        asks.clear()
        for d in members:
            asks[d.id] = asked_of(d.id)
            for e, count in asks[d.id].items():
                if count:
                    totals[e] = totals.get(e, 0) + count
        return totals

    def divide(e: int) -> list[_Share]:
        """Share an edge among leaves, then their sources and ways of arrival."""
        if separate_claims:
            # Members are in claim order. Each has one source, so only the
            # division between leaves and the later split among ways are needed.
            entries = [(d.id, count) for d in members if (count := asks[d.id].get(e))]
            weights = [count for _, count in entries]
            grants = highest_averages(min(residual[e], sum(weights)), weights)
            return [
                _Share(name, count, grant)
                for (name, count), grant in zip(entries, grants, strict=True)
            ]
        rows: dict[str, list[tuple[str, int]]] = {}
        for d in members:
            if count := asks[d.id].get(e):
                rows.setdefault(row_of[d.id], []).append((d.id, count))
        claims = sorted(rows.items())
        totals = [sum(count for _, count in entries) for _, entries in claims]
        passing = min(residual[e], sum(totals))
        out: list[_Share] = []
        for (_, entries), keep in zip(
            claims, highest_averages(passing, totals), strict=True
        ):
            by_source: dict[str, list[tuple[str, int]]] = defaultdict(list)
            for name, count in entries:
                by_source[by_id[name].source].append((name, count))
            sources = [sorted(by_source[name]) for name in sorted(by_source)]
            for source_rows, source_keep in zip(
                sources,
                highest_averages(
                    keep, [sum(count for _, count in rows) for rows in sources]
                ),
                strict=True,
            ):
                for (name, count), part in zip(
                    source_rows,
                    highest_averages(source_keep, [count for _, count in source_rows]),
                    strict=True,
                ):
                    out.append(_Share(name, count, part))
        return out

    def reduced(
        limits: dict[str, _Limits], shares: Mapping[int, Iterable[_Share]]
    ) -> dict[str, _Limits]:
        """The limits with those of further edges, for the demands that lose there."""
        out = {name: dict(rows) for name, rows in limits.items()}
        for e, rows in shares.items():
            for share in rows:
                if share.passing < share.asked:
                    out.setdefault(share.name, {})[e] = split_entries(
                        by_id[share.name], e, share.passing
                    )
        return out

    def in_order(full: list[int]) -> dict[str, _Limits]:
        """Settle the full edges in the order of the traffic, a ring in rounds.

        Each ring has a procedure of its own, so that traffic that meets a router
        again in one part of the network does not change what another part carries.
        """
        first: dict[tuple[str, int, int], int] = {}
        walks = []
        unordered: list[set[int]] = []
        tangled: set[int] = set()
        for d in members:
            crossed = {e for e in full if asks[d.id].get(e)}
            if crossed and d.mode == HASH:
                # The walk of microflows does not show what they meet first.
                unordered.append(crossed)
                tangled |= crossed
            elif crossed:
                trial[d.id] = rates(d, {}, first, apart=bool(numbers[d.id]), whole=True)
                walk = trial[d.id].walk
                assert walk is not None
                plan = plan_of(d, (d.source,), trial[d.id].apart)
                walks.append(_steps(plan, walk.transmissions))
                for e in crossed:
                    entries = tuple(sorted(trial[d.id].sent(e)))
                    if (
                        len(entries) > 1 and _shared_order(plan, entries) is None
                    ) or any(_comes_back(plan, entry) for entry in entries):
                        tangled.add(e)  # The traffic can wait for itself there.
            for policy, (start, count) in numbers[d.id].items():
                first[policy] = start + count
        limits: dict[str, _Limits] = {}
        for edges, again in loss_groups(full, residual, walks, unordered):
            if not again:
                arrivals()
                wanted = reduced(limits, {e: divide(e) for e in edges})
                renew(members, trial, numbers, limits, wanted)
                limits = wanted
            elif tangled.isdisjoint(edges):
                limits = in_rounds(edges, limits)
            else:
                limits = from_full_load(limits, limits, frozenset(edges))
        return limits

    def from_full_load(
        limits: dict[str, _Limits],
        settled: dict[str, _Limits],
        edges: Collection[int],
    ) -> dict[str, _Limits]:
        """Repeat the loss rule on some edges at once, from all that comes to them.

        ``settled`` are the limits of the edges before them. The first round goes on
        from ``limits``, which stay if they hold already.
        """
        seen: set[tuple] = set()
        contenders: set[str] = set()
        congested: set[int] = set()
        rounds: int | None = max(64, len(edges) + 1)
        for _ in range(max(64, len(edges) + 1)):
            over = [
                e
                for e, asked in arrivals().items()
                if e in edges and asked > residual[e]
            ]
            wanted = reduced(settled, {e: divide(e) for e in over})
            if limits == wanted:
                return limits
            signature = tuple(
                (name, tuple((e, tuple(rows[e].items())) for e in sorted(rows)))
                for name, rows in sorted(wanted.items())
            )
            if signature in seen:
                rounds = None
                break
            seen.add(signature)
            for name, rows in wanted.items():
                if own := rows.keys() & set(over):
                    contenders.add(row_of[name])
                    congested |= own
            renew(members, trial, numbers, limits, wanted)
            limits = wanted
        raise SharingDidNotSettle(
            members[0].priority,
            contenders,
            ((e, edge_links[e]) for e in congested),
            rounds,
        )

    def in_rounds(
        edges: tuple[int, ...], limits: dict[str, _Limits]
    ) -> dict[str, _Limits]:
        """Settle edges that lose traffic for each other.

        The first round starts from nothing carried. Each one sends all that comes
        to the ring again and shares every edge by what the last round carried. The
        static loss rule goes through the same states, so both find the same one.
        """
        nonlocal ring
        crossing = {
            d.id: [e for e in edges if e in plan_edges(d)]
            for d in members
            if d.mode == FLUID and not plan_edges(d).isdisjoint(edges)
        }
        ring = frozenset(edges)
        carried: dict[tuple[str, int], dict[_Entry | None, int]] = {}
        past: dict[tuple[str, int], dict[_Entry | None, int]] | None = None
        current, shares = limits, {}
        settled = False
        rounds = 64 * len(edges)
        for _ in range(rounds):
            wanted = dict(limits)
            for name, own in crossing.items():
                wanted[name] = {
                    **limits.get(name, {}),
                    **{e: carried.get((name, e), {}) for e in own},
                }
            renew(members, trial, numbers, current, wanted)
            current = wanted
            arrivals()
            shares = {e: divide(e) for e in edges}
            now: dict[tuple[str, int], dict[_Entry | None, int]] = {}
            for e, rows in shares.items():
                for name, _, passing in rows:
                    parts = split_entries(by_id[name], e, passing)
                    if None in parts:
                        (entry,) = trial[name].sent(e)
                        parts = {entry: passing}
                    if parts := {entry: x for entry, x in parts.items() if x}:
                        now[name, e] = parts
            if now == carried:
                settled = True
                break
            if now == past:
                rounds = None
                break
            past, carried = carried, now
        out = reduced(limits, shares) if settled else {}
        ring = frozenset()
        for name in crossing:
            del trial[name]
        if not settled:
            raise SharingDidNotSettle(
                by_id[next(iter(crossing))].priority,
                {row_of[name] for name in crossing},
                ((e, edge_links[e]) for e in edges),
                rounds,
            )
        renew(members, trial, numbers, limits, out)
        return out

    def plan_edges(d: Demand) -> frozenset[int]:
        plan = plan_of(d, (d.source,), bool(numbers[d.id]))
        return frozenset(leg.edge_id for row in plan.decisions for leg in row[2])

    ring: frozenset[int] = frozenset()
    """The edges that rounds cut at present."""
    asks: dict[str, dict[int, int]] = {}
    """What each demand of a priority brought to each edge at the last count."""

    for priority, group in groupby(active, key=lambda d: d.priority):
        members = list(group)
        separate_claims = all(d.claim is None for d in members)
        row_of = {d.id: d.claim if d.claim is not None else d.id for d in members}
        by_id = {d.id: d for d in members}
        reductions: dict[str, _Limits] = {}
        trial: dict[str, _FlowUnits] = {}
        numbers: dict[str, _Numbers] = {}
        renew(members, trial, numbers, reductions, {})
        full = [e for e, asked in arrivals().items() if asked > residual[e]]
        if full and admission == 'controlled':
            e = min(full)
            names = sorted({row_of[name] for name in trial if asked_of(name).get(e)})
            raise ControlledAdmissionBinds(e, edge_links[e], priority, names)
        native = (
            _installed_losses(
                members, residual, sizes, lambda d: plan_of(d, (d.source,))
            )
            if full and separate_claims
            else None
        )
        if native is not None:
            trial = native
        elif full:
            # The rule for all links at once confirms the state, or finds one.
            limits = from_full_load(in_order(full), {}, range(n))
            for d in members:
                if d.mode != FLUID or not (own := limits.get(d.id)):
                    continue
                plan = plan_of(d, (d.source,), trial[d.id].apart)
                if any(again for _, again in plan.components):
                    first = {
                        policy: start for policy, (start, _) in numbers[d.id].items()
                    }
                    _check_loop_divisions(
                        plan,
                        {d.source: Fraction(1)},
                        sizes[d.id],
                        own,
                        d.id,
                        None if lsp_units is None else _Numbering(lsp_units, first),
                    )

        for d in members:
            result = trial[d.id]
            for e, r in result.offered.items():
                offered[e] += r
            for e, r in result.carried.items():
                carried[e] += r
                residual[e] -= r
            wire, policies = result.wire, result.policies
            if result.walk is not None:
                whole = 1 if result.scale > 1 else sizes[d.id]
                rate = float(sizes[d.id] * quantum)
                payload = (
                    inner_payload_size(d.template) if d.template else d.payload_size
                )
                wire = _wire_rates(result.walk, payload, rate, whole)
                policies = _scaled_outcomes(result.walk, rate, whole)
            for e, r in wire[0].items():
                wire_offered[e] += r
            for e, r in wire[1].items():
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
                ),
                _policy_deliveries(policies),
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
        inputs,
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
                previous,
                classes=report.classes,
                deps=report.deps,
                inputs=report.inputs,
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
        self,
        state: NetworkState,
        admission: Admission,
        q: Fraction | float | int,
        lsp_units: LspUnits | None = None,
    ) -> NetworkState:
        if not self._limit:
            return derive_placement(state, admission, q=q, lsp_units=lsp_units)
        # The immutable roots cover physical failures, FIB installs,
        # tunnel changes and device configuration, even at a demand tick.
        base = self._base
        if (
            state.devices is not base.devices
            or state.links is not base.links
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
        result = derive_placement(state, admission, q=q, lsp_units=lsp_units)
        if len(self._reports) == self._limit:
            self._reports.pop(next(iter(self._reports)))
        self._reports[key] = result.placement
        return result


def _same_cache(a: PlacementReport, b: PlacementReport) -> bool:
    if a.inputs is None or b.inputs is None or not a.inputs.same(b.inputs):
        return False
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
    'edge_of_location',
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


def _scaled_outcomes(
    walk: ClassResult | SourceResult, rate: float, whole: int
) -> tuple:
    return tuple(
        (d, c, e, r, w, float(f / whole) * rate)
        for d, c, e, r, w, f in walk.policy_outcomes
    )


def _packet_token(packet: Any) -> tuple:
    """Forwarding-relevant header stack, independent of the producing path.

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


def _state_from_packet(packet: Any, stage: int) -> _PacketState:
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
        stage,
        _packet_token(packet),
    )
