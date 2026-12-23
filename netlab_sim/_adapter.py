"""Translate bound model rows to simulation entities and recorded table rows."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from heapq import heapify, heappop, heappush
from ipaddress import IPv4Address, IPv6Address
from itertools import takewhile
from typing import TYPE_CHECKING, NoReturn, cast

import netlab_model as nm  # pyright: ignore[reportMissingImports]

from netlab_sim._agents import (
    BgpAgent,
    BgpConfig,
    OpenRAgent,
    OpenRConfig,
    TunnelSteering,
)
from netlab_sim._agents.open_r import TimerError
from netlab_sim._core import SimTime
from netlab_sim._model import derive
from netlab_sim._model import forwarding as fw
from netlab_sim._model import srv6 as sr
from netlab_sim._model.addressing import AddressFamily
from netlab_sim._model.flows import (
    Admission,
    AmbiguousLoopShares,
    ControlledAdmissionBinds,
    SharingDidNotSettle,
    _capacity_units,
    edge_of_location,
)
from netlab_sim._model.igp import oracle_igp
from netlab_sim._model.network import Network, _View
from netlab_sim._model.routing import Nexthop
from netlab_sim._model.state import PMap
from netlab_sim._runtime.maintenance import (
    LimitBucket,
    PlanAdmission,
    WorkId,
    WorkSlot,
    _rank_key,
)

if TYPE_CHECKING:
    from netlab_sim._loads import _DirectedEdge
    from netlab_sim._model.flows import PlacementReport
    from netlab_sim._model.state import NetworkState
    from netlab_sim._runtime import Simulation
    from netlab_sim._tunnels import Controller, Installed, TunnelControl


_MAX_EXACT_COUNTS = 2**53

MAX_MESHES = 63
"""A mesh is a DSCP other than 0, and a DSCP has 6 bits."""

_LOOPBACK, _TUNNEL_LOOPBACK, _TUNNELED = 0x0A000001, 0x0B000001, 0x0C000001
"""The first loopback of node 0, its second, and its address behind tunnels."""
_TUNNEL_END = (0x20010DB8 << 96) + 1


def _refuse(
    message: str,
    place: nm.Place | tuple[nm.Place, ...],
    *elements: str,
    rule: str = 'release-1',
) -> NoReturn:
    places = place if isinstance(place, tuple) else (place,)
    raise nm.Refused((nm.Refusal(rule, message, places, elements),))


@dataclass(frozen=True, slots=True)
class Flow:
    id: str
    demand: str
    expansion: int
    source: int
    destination: int
    units: int
    priority: int
    mesh: int = 0
    """The number of its mesh from 1, 0 outside a mesh."""


@dataclass(frozen=True, slots=True)
class Wire:
    row: int
    id: str
    port: str
    """The name of its port at either end."""
    external: bool
    """It joins two ASes: BGP runs over it and the IGP does not."""
    name: str
    a: int
    b: int
    capacity: int
    present: int
    expanded: bool
    metrics: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class GateRequest:
    """Static questions and bound states for one maintenance decision."""

    questions: tuple[str, ...]
    time: Fraction
    case: nm.EffectiveTimeCase
    admitted: tuple[nm.TimedTask, ...]
    candidate: nm.TimedTask | None
    candidate_effect: nm.PlanState | None
    candidate_case: nm.EffectiveTimeCase


Gate = Callable[[GateRequest], nm.GateResult]


class CallbackError(Exception):
    """Keep callback errors out of the run's stop and adapter-refusal paths."""

    def __init__(self, original: Exception) -> None:
        self.original = original


class GateStopped(RuntimeError):
    def __init__(self, reason: Mapping[str, nm.RecordValue]) -> None:
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Event:
    instant: Fraction
    position: int
    element: object
    kind: str
    cause: nm.RecordValue | None
    change: dict[str, object] | None = None
    batch: int | None = None
    reason: nm.RecordValue | None = None
    installed: dict[str, nm.RecordValue] | None = None
    """The cycle of the controller, for ``tunnels_installed`` only."""


def _shown(value: Fraction) -> str:
    """Spell an exact amount as an integer, a float that reads back exactly, or a ratio."""
    if value.denominator == 1:
        return str(value.numerator)
    number = float(value)
    return repr(number) if Fraction(number) == value else str(value)


def _copy_record(value: nm.RecordValue) -> nm.RecordValue:
    if isinstance(value, Mapping):
        return {key: _copy_record(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, str):
        return tuple(_copy_record(item) for item in value)
    return value


def _place(model: nm.Model, kind: str, row: int, field: str) -> nm.Place:
    table = model.tables()[kind]
    col = table.get_column(field)
    if col is not None and int(col.place[row]) >= 0:
        return model.place(int(col.place[row]))
    base = model.place(int(table.column('address').place[row]))
    return nm.Place(base.source, base.line, base.column, (*base.key_path, field))


def require_gate(request: nm.Request, gate: Gate | None) -> None:
    if gate is None and request.time is not None:
        model = request.model
        for plan in request.time.maintenance:
            if plan.gate:
                row = int(model.maintenance.rows((plan.name,))[0])
                _refuse(
                    f'{plan.name}: maintenance gate requires a caller; use `netlab run`',
                    _place(model, 'maintenance', row, 'gate'),
                    plan.name,
                )


def require_controller(
    request: nm.Request, controller: Controller | None
) -> Controller | None:
    """The callback of a question that has a controller, None for the others."""
    if request.controller is None:
        return None
    if controller is None:
        model = request.model
        row = request.controller.domain
        name = model.domains.addresses[row]
        _refuse(
            f'{name}: the controller of its meshes requires a caller; use `netlab run`',
            _place(model, 'domains', row, 'meshes'),
            name,
        )
    return controller


class ModelNetwork:
    """The native network and its stable model identity map."""

    def __init__(self, request: nm.Request) -> None:
        assert request.time is not None
        self.request, self.time = request, request.time
        model, network = request.model, request.network
        self.nodes = model.nodes.addresses
        self.router_rows = tuple(map(int, network.leaves))
        self.device_names = tuple(f'r{i:08x}' for i in range(len(self.nodes)))
        self.node_rows = dict(
            zip(self.device_names, range(len(self.nodes)), strict=True)
        )
        self.ips = tuple(_LOOPBACK + i for i in range(len(self.nodes)))
        self.demands = model.demands.address(request.demands.rows)
        self.question_place = self.place(
            'questions', int(model.questions.rows((request.question,))[0])
        )
        self.scale = 1000 if self.time.unit == 'ms' else 1
        self.forwards = request.model.links.column('forwards')
        self.multiple = {
            name: len(model.links.rows((name,))) != 1
            for name in set(model.links.addresses)
        }
        self.weights: dict[tuple[int, int], int] | None = None
        self.weighted: set[int] = set()
        """Routers that a weight table lists."""
        self.unweighted: set[tuple[int, int]] = set()
        """Links and senders that a weight table leaves without a positive weight."""
        self.weight_place: nm.Place | None = None
        self.admission: Admission = 'none'
        self.bgp: nm.BgpPlan | None = None
        self.open_r = False
        self.multipath = True
        self.meshes = tuple(
            dict.fromkeys(
                policy.mesh
                for policy in (
                    request.forwarding_models[i] for i in request.demands.forwarding
                )
                if policy.mesh is not None
            )
        )
        """The names of the meshes in use. A mesh is its position here plus 1."""
        self.domain = self._routing()
        resolution = network.units.resolution
        if resolution == 'auto':
            _refuse(
                'NetLab-Sim needs an explicit units.resolution; automatic quantum planning is unavailable',
                model.units.resolution.place
                if isinstance(model.units.resolution, nm.Stated)
                else nm.Place(
                    self.question_place.source, key_path=('units', 'resolution')
                ),
                request.question,
            )
        assert resolution != 'auto'
        self.q = Fraction(resolution)
        igp_links = None if self.bgp is None else frozenset(self.bgp.igp_links)
        self.igp = igp_links is None or bool(igp_links)
        self.flows = tuple(self._flows())
        self.tunnel_pairs = self._tunnel_pairs()
        self._check_heads()
        self.ports: dict[str, Wire] = {}
        native = self.network = Network(q=1, admission=self.admission)
        # A floating-point baseline timestamp would promote exact timer sums.
        native.clock = lambda: 0
        wires: dict[int, Wire] = {}
        usable = set(self.router_rows)
        with native.batch():
            devices = {
                i: native.add_device(
                    self.device_names[i],
                    local_repair=bool(network.node_local_repair[i]),
                    fib_update_time=self._fib(i, missing=0),
                    spf_delay=self._spf(missing=0),
                )
                for i in self.router_rows
            }
            for i, device in devices.items():
                device.add_loopback('lo', ipv4=(f'{IPv4Address(self.ips[i])}/32',))
            for i, raw in enumerate(network.link_rows):
                row = int(raw)
                a, b = int(network.a[i]), int(network.b[i])
                name = model.links.addresses[row]
                capacities = tuple(
                    Fraction(column.value_at(i))
                    for column in (network.capacity.from_a, network.capacity.from_b)
                )
                if a not in usable or b not in usable:
                    continue
                cap = self._capacity(row, capacities) if any(capacities) else 0
                metrics = tuple(
                    int(column.value_at(i))
                    for column in (network.metric.from_a, network.metric.from_b)
                )
                if any(c and m < 1 for c, m in zip(capacities, metrics, strict=True)):
                    _refuse(
                        f'{name}: NetLab-Sim needs a positive metric on an active direction',
                        self.place('links', row, 'metric'),
                        self.request.model.links.identity(row),
                    )
                interface = f'p{i:08x}'
                external = igp_links is not None and row not in igp_links
                if (external or self.open_r) and not all(capacities):
                    protocol = 'BGP' if external else 'Open/R'
                    _refuse(
                        f'{name}: NetLab-Sim needs capacity in both directions of a link that {protocol} runs over',
                        self.place('links', row, 'capacity'),
                        self.request.model.links.identity(row),
                    )
                ends = [
                    devices[end].add_ethernet(
                        interface,
                        speed=max(1, cap),
                        unnumbered=True,
                        metric=max(1, metric),
                        carrier_delay_up=0,
                        carrier_delay_down=self._detection(end),
                        igp_weight=self._weight(row, end)
                        if capacities[0 if end == a else 1]
                        else 1,
                        igp=not external,
                        forwarding_v6=True if self.meshes else None,
                    )
                    for end, metric in zip((a, b), metrics, strict=True)
                ]
                delay, delay_back = self._delays(i)
                wire = native.add_link(
                    *ends, capacity=cap, delay=delay, delay_back=delay_back
                )
                a, b = (self.node_rows[device] for device, _ in wire.endpoints)
                if int(network.a[i]) != a:
                    capacities = capacities[::-1]
                    metrics = metrics[::-1]
                absent = sum(
                    1 << d for d, capacity in enumerate(capacities) if not capacity
                )
                if absent:
                    wire.configure(excluded=absent)
                wires[row] = Wire(
                    row,
                    wire.id,
                    interface,
                    external,
                    name,
                    a,
                    b,
                    cap,
                    3 ^ absent,
                    self.multiple[name],
                    tuple(max(1, metric) for metric in metrics),
                )
                self.ports[interface] = wires[row]
            for flow in self.flows:
                native.add_demand(
                    flow.id,
                    self.device_names[flow.source],
                    str(IPv4Address(self.address(flow))),
                    flow.units,
                    priority=flow.priority,
                    dscp=flow.mesh,
                    claim=flow.id.split('/')[0],
                )
        self.wires = wires
        if self.open_r:
            self._add_open_r(native)
        elif self.igp:
            native.add_source(oracle_igp)
        if self.meshes:
            self._add_tunnel_ends(native)
        if self.bgp is not None:
            self._add_speakers(native, self.bgp)
        if not self.flows:
            native.place()
        self.wire_ids = {wire.id: wire for wire in wires.values()}

    def _delays(self, position: int) -> tuple[SimTime, SimTime]:
        """How long a routing message takes from each end. Traffic does not wait for it."""
        if self.bgp is None and not self.open_r:
            return 0, 0
        delay = self.request.network.delay
        return (
            self.seconds(delay.from_a.value_at(position)),
            self.seconds(delay.from_b.value_at(position)),
        )

    def _add_open_r(self, native: Network) -> None:
        assert self.domain is not None
        read_timers = getattr(self.time, 'open_r_timers', None)
        if read_timers is None:
            _refuse(
                'Use a NetLab-Model version with Open/R support',
                self.place('domains', self.domain, 'forwarding'),
                self.request.model.domains.addresses[self.domain],
            )
        timers = {
            key: self.seconds(value)
            for key, value in read_timers(self.request.model, self.domain).items()
        }
        ports: dict[int, list[str]] = defaultdict(list)
        for wire in self.wires.values():
            if not wire.external:
                for end in (wire.a, wire.b):
                    ports[end].append(wire.port)
        for node in self.router_rows:
            try:
                config = OpenRConfig(
                    self.ips[node],
                    tuple(ports[node]),
                    spf_delay=self._spf(),
                    heartbeat_start=0,
                    second_loopback=_TUNNEL_LOOPBACK + node if self.meshes else None,
                    **timers,
                )
            except TimerError as exc:
                _refuse(
                    str(exc),
                    tuple(
                        self.place('domains', self.domain, field)
                        for field in exc.fields
                        if field in timers or field == 'spf_delay'
                    ),
                    self.request.model.domains.addresses[self.domain],
                    rule='range',
                )
            native.add_agent(self.device_names[node], OpenRAgent(config))

    def address(self, flow: Flow) -> int:
        """Where the flow goes. A meshed flow has an address of its own there."""
        if flow.mesh:
            return _TUNNELED + flow.destination
        return self.ips[flow.destination]

    @staticmethod
    def endpoint(node: int) -> int:
        """The IPv6 address that ends the tunnels to a router."""
        return _TUNNEL_END + node

    def far_end(self, link: int, node: int) -> int:
        wire = self.wires[link]
        return wire.b if node == wire.a else wire.a

    def _tunnel_pairs(self) -> tuple[tuple[int, int, int], ...]:
        """The mesh, head and tail of every group of tunnels.

        Without BGP these are the ends of the demands. With it traffic can leave
        an AS at any router that has an eBGP session, so they are ends too.
        """
        pairs: dict[tuple[int, int, int], None] = {}
        ends: dict[int, set[int]] = {i: set() for i in range(1, len(self.meshes) + 1)}
        for flow in self.flows:
            if flow.mesh:
                pairs[flow.mesh, flow.source, flow.destination] = None
                ends[flow.mesh].update((flow.source, flow.destination))
        if self.bgp is None:
            return tuple(pair for pair in pairs if pair[1] != pair[2])
        sessions = self.bgp.sessions
        borders = {
            int(end)
            for a, b, link in zip(
                sessions.a.tolist(),
                sessions.b.tolist(),
                sessions.link.tolist(),
                strict=True,
            )
            if link >= 0
            for end in (a, b)
        }
        return tuple(
            (mesh, head, tail)
            for mesh, members in ends.items()
            for head in sorted(members | borders)
            for tail in sorted(members | borders)
            if head != tail and self.bgp.asn[head] == self.bgp.asn[tail]
        )

    def _add_tunnel_ends(self, native: Network) -> None:
        """Give every router the addresses and SIDs that tunnels are made of."""
        for node in self.router_rows:
            device = native.device(self.device_names[node])
            second = f'{IPv4Address(_TUNNEL_LOOPBACK + node)}/32'
            end = f'{IPv6Address(self.endpoint(node))}/128'
            device.add_loopback('tunnels', ipv4=(second,), ipv6=(end,))
            device.add_locator('tunnels', structure=sr.F3216_GIB, node_id=node + 1)
            device.add_local_sid(sr.END_DT46, structure=sr.F3216_TERMINAL)
        for wire in self.wires.values():
            for node in () if wire.external else (wire.a, wire.b):
                native.device(self.device_names[node]).add_local_sid(
                    sr.END_X,
                    interface=wire.port,
                    structure=sr.F3216_LIB,
                    flavors=sr.NEXT_CSID,
                    persistent=True,
                )
        colors = tuple((mesh, mesh) for mesh in range(1, len(self.meshes) + 1))
        reached = {flow.destination for flow in self.flows if flow.mesh}
        for node in sorted(reached):
            native.device(self.device_names[node]).add_route(
                f'{IPv4Address(_TUNNELED + node)}/32', ['receive']
            )
        if self.bgp is None:
            for head, tail in {pair[1:]: None for pair in self.tunnel_pairs}:
                steer = sr.PolicyByClass(self.endpoint(tail), colors)
                native.device(self.device_names[head]).add_route(
                    f'{IPv4Address(_TUNNELED + tail)}/32', [Nexthop(policy=steer)]
                )

    def _add_speakers(self, native: Network, bgp: nm.BgpPlan) -> None:
        """Run BGP on every router, with its peers in the order of the nodes."""
        ports: dict[int, list[tuple[int, str]]] = defaultdict(list)
        mesh: dict[int, list[int]] = defaultdict(list)
        for a, b, link in zip(
            bgp.sessions.a.tolist(),
            bgp.sessions.b.tolist(),
            bgp.sessions.link.tolist(),
            strict=True,
        ):
            for near, far in ((a, b), (b, a)):
                if link < 0:
                    mesh[near].append(far)
                else:
                    ports[near].append((far, self.wires[link].port))
        reached = {flow.destination for flow in self.flows if flow.mesh}
        prefixes = frozenset((_TUNNELED + node, 32) for node in reached)
        colors = tuple((mesh, mesh) for mesh in range(1, len(self.meshes) + 1))
        ends: dict[int, dict[int, int]] = defaultdict(dict)
        for node in self.router_rows if self.meshes else ():
            ends[bgp.asn[node]][_TUNNEL_LOOPBACK + node] = self.endpoint(node)
        tables = {asn: PMap(sorted(rows.items())) for asn, rows in ends.items()}
        for node in self.router_rows:
            config = BgpConfig(
                asn=bgp.asn[node],
                loopback=self.ips[node],
                ports=tuple(port for _, port in sorted(ports[node])),
                mesh=tuple(self.ips[far] for far in sorted(mesh[node])),
                multipath=self.multipath,
                drain_asn=bgp.drain_asn,
                decision_delay=self.seconds(bgp.decision_delay),
                tunnels=TunnelSteering(
                    _TUNNEL_LOOPBACK + node,
                    prefixes,
                    tables[bgp.asn[node]],
                    colors,
                    (_TUNNELED + node, 32) if node in reached else None,
                )
                if self.meshes
                else None,
            )
            native.add_agent(self.device_names[node], BgpAgent(config))

    def place(self, kind: str, row: int, field: str = 'address') -> nm.Place:
        return _place(self.request.model, kind, row, field)

    def seconds(self, value: nm.Number) -> Fraction:
        return Fraction(value) / self.scale

    def offset(self, value: SimTime) -> Fraction:
        return Fraction(value) * self.scale

    def _detection(self, node: int) -> SimTime:
        # The module checks the live reporters as part of binding each effective case.
        column = self.request.model.nodes.get_column('detection_time')
        if column is None or column.state[node] != nm.State.STATED:
            return 0
        return self.seconds(self.time.detection_time(self.request.model, node))

    def _routing(self) -> int | None:
        model, network = self.request.model, self.request.network
        routing_rows = tuple(map(int, nm.routing_mask(model.domains).nonzero()[0]))
        if len(routing_rows) > 1:
            names = tuple(model.domains.address(routing_rows))
            _refuse(
                f'Domain-scoped routing is unavailable for {", ".join(names)}',
                tuple(self.place('domains', row) for row in routing_rows),
                *names,
            )
        policies = [p for p in self.request.forwarding_models if p.mesh is None]
        if self.request.controller is not None:
            self._check_meshes()
            policies.append(self.request.controller.forwarding)
        for forwarding in policies:
            assert forwarding.domain is not None
            name = model.domains.addresses[forwarding.domain]
            self.admission = forwarding.admission
            selected = forwarding.options.get('edge_weights')
            if forwarding.options.get('allocation') == 'weighted':
                if not isinstance(selected, str):
                    _refuse(
                        f'{name}: NetLab-Sim needs an explicit vector for weighted forwarding',
                        forwarding.place(('allocation',)),
                        name,
                    )
                vector = forwarding.weights[selected]
                self.weight_place = forwarding.place(('weights', selected))
                self.weights = {
                    (edge.link, int(edge.from_)): value
                    for edge, value in vector.entries
                }
                self.weighted = {sender for _, sender in self.weights}
                if len(self.weights) != len(vector.entries):
                    _refuse(
                        f'{name}: the weight vector repeats a sending direction',
                        forwarding.place(('weights', selected)),
                        name,
                    )
            defaults = {
                'allocation': 'weighted' if self.weights is not None else 'equal',
                'edge_weights': selected,
                'source_allocation': 'equal',
                'multipath': True,
                'parallel_edges': True,
            }
            self.open_r = (
                forwarding.routing == 'open_r'
                or forwarding.options.get('igp') == 'open_r'
            )
            if forwarding.routing == 'bgp':
                self.bgp = self.request.bgp
                self.multipath = bool(forwarding.options.get('multipath', True))
                defaults.update(
                    igp='open_r' if self.open_r else 'shortest_paths',
                    multipath=self.multipath,
                )
            for field, value in forwarding.options.items():
                if field not in defaults or value != defaults[field]:
                    _refuse(
                        f'{name}: unsupported forwarding option {field}={value!r}',
                        forwarding.place((field,)),
                        name,
                    )
        if routing_rows:
            domain = network.routing_domains[0]
            (domain_row,) = routing_rows
            outside = set(map(int, network.leaves)) - set(domain.nodes)
            if outside:
                names = tuple(self.nodes[node] for node in sorted(outside))
                _refuse(
                    f'NetLab-Sim cannot route outside the single routing domain: {", ".join(names)}',
                    self.place('domains', domain_row),
                    *names,
                )
            return domain_row
        return None

    def _check_meshes(self) -> None:
        """Refuse what the routers and the controller here do not do."""
        request, model = self.request, self.request.model
        assert request.controller is not None
        meshes = [p for p in request.forwarding_models if p.mesh is not None]
        for policy in (*meshes, request.controller.forwarding):
            assert policy.domain is not None
            name = model.domains.addresses[policy.domain]
            if policy.mesh is not None:
                name = f'{name}/{policy.mesh}'
            if policy.admission != 'none':
                _refuse(
                    f'{name}: NetLab-Sim runs meshes, and the forwarding beside them, '
                    'with admission: none only',
                    policy.place(('admission',)),
                    name,
                )
        if len(meshes) > MAX_MESHES:
            _refuse(
                f'NetLab-Sim runs at most {MAX_MESHES} meshes. Found {len(meshes)}',
                self.question_place,
                request.question,
            )
        if self.time.maintenance and not (
            request.controller.forwarding.routing == 'open_r'
            or request.controller.forwarding.options.get('igp') == 'open_r'
        ):
            plan = self.time.maintenance[0].name
            _refuse(
                f'{plan}: NetLab-Sim does not run maintenance beside meshes',
                self.place('maintenance', int(model.maintenance.rows((plan,))[0])),
                plan,
            )

    def _check_heads(self) -> None:
        for head in dict.fromkeys(pair[1] for pair in self.tunnel_pairs):
            if self.request.network.node_switchover[head]:
                name = self.nodes[head]
                _refuse(
                    f'{name}: NetLab-Sim does not implement switchover: true at the '
                    'head of a mesh',
                    self.place('nodes', head, 'switchover'),
                    name,
                )

    def binding_refusal(self, tied: ControlledAdmissionBinds) -> NoReturn:
        wire = self.wire_ids[tied.link]
        sender = self.nodes[wire.b if tied.edge % 2 else wire.a]
        name = self.request.model.links.identity(wire.row)
        demands = self._demand_names(tied.claims)
        _refuse(
            f'Controlled admission binds on {name} from {sender}, priority {tied.priority}, '
            f'demands {", ".join(demands)}',
            self.place('links', wire.row, 'capacity'),
            name,
            sender,
            *demands,
        )

    def _demand_names(self, claims: tuple[str, ...]) -> tuple[str, ...]:
        mapping = {flow.id.split('/')[0]: flow.demand for flow in self.flows}
        return tuple(sorted({mapping[claim] for claim in claims}, key=nm.address_order))

    def sharing_refusal(self, error: SharingDidNotSettle) -> NoReturn:
        model = self.request.model
        demands = self._demand_names(error.claims)
        wires = sorted(self.wire_ids[link].row for link in error.links)
        names = tuple(model.links.identity(row) for row in wires)
        places = tuple(self.place('links', row, 'capacity') for row in wires) + tuple(
            self.place('demands', row) for row in map(int, model.demands.rows(demands))
        )
        _refuse(
            f'Capacity sharing did not settle at priority {error.priority} for demands '
            f'{", ".join(demands)} on links {", ".join(names)}',
            places,
            *demands,
            *names,
        )

    def loop_refusal(self, error: AmbiguousLoopShares) -> NoReturn:
        router = self.nodes[self.node_rows[error.router]]
        flow = next(flow for flow in self.flows if flow.id == error.demand)
        row = int(self.request.demands.rows[self.demands.index(flow.demand)])
        _refuse(
            f'{router}: NetLab-Sim cannot assign the loop shares of demand {flow.demand!r} unambiguously',
            self.place('demands', row),
            router,
            flow.demand,
        )

    def _weight(self, row: int, end: int) -> int:
        """Return the weight of a sending direction, one at a router that lists none.

        A direction without a usable weight also gets one, because routing
        decides later whether it is a next hop. `check_weights` refuses it then.
        """
        if self.weights is None or end not in self.weighted:
            return 1
        value = self.weights.get((row, end), 0)
        if value < 1:
            self.unweighted.add((row, end))
            return 1
        return value

    def check_weights(
        self, state: NetworkState, at: SimTime, causes: Iterable[tuple[str, str]]
    ) -> None:
        """Refuse a next hop that carries a demand but has no positive weight."""
        if not self.unweighted:
            return
        for flow in self.flows:
            if flow.mesh:
                continue
            seen = {flow.source}
            pending = [flow.source]
            for node in pending:
                if node == flow.destination:
                    continue
                router = self.device_names[node]
                device = state.devices[router]
                fib = device.fibs.get(AddressFamily.IPV4)
                entry = None if fib is None else fib.lookup(self.ips[flow.destination])
                group = None if fib is None or entry is None else fib.group(entry)
                if group is None:
                    continue
                legs, _ = fw.live_legs(_View(state, router), group, AddressFamily.IPV4)
                wires = [
                    self.wire_ids[device.interfaces[hop.interface].link] for hop in legs
                ]
                for wire in sorted(wires, key=lambda wire: wire.row):
                    if (wire.row, node) in self.unweighted:
                        self._refuse_weight(wire.row, node, at, causes)
                    end = wire.b if wire.a == node else wire.a
                    if end not in seen:
                        seen.add(end)
                        pending.append(end)

    def _refuse_weight(
        self, row: int, node: int, at: SimTime, causes: Iterable[tuple[str, str]]
    ) -> NoReturn:
        assert self.weights is not None and self.weight_place is not None
        router, links = self.nodes[node], self.request.model.links
        name, link = links.identity(row), links.addresses[row]
        shown = link if len(links.rows((link,))) == 1 else name
        down = ', '.join(repr(element) for _, element in causes)
        case = f' at {self.offset(at)} {self.time.unit}'
        case += f' with {down} failed' if down else ''
        if (row, node) in self.weights:
            _refuse(
                f'router {router!r} has weight 0 for its next hop {shown!r}{case}. '
                'NetLab-Sim needs a positive weight there',
                self.weight_place,
                router,
                name,
            )
        _refuse(
            f'router {router!r} has weights but none for its next hop {shown!r}{case}. '
            'Write one',
            self.weight_place,
            router,
            name,
            rule='rule-refused',
        )

    def _flows(self) -> Iterator[Flow]:
        columns = self.request.demands
        pairs = self.request.pairs
        total = 0
        demand_indices = {int(row): i for i, row in enumerate(columns.rows)}
        numbers = {name: i for i, name in enumerate(self.meshes, 1)}
        meshes = [
            0 if policy.mesh is None else numbers[policy.mesh]
            for policy in (
                self.request.forwarding_models[i] for i in columns.forwarding
            )
        ]
        for i, (row, units, reason) in enumerate(
            zip(columns.rows, pairs.demand_units(self.q), pairs.reasons, strict=True)
        ):
            if reason is not None:
                continue
            total += units
            if total > _MAX_EXACT_COUNTS:
                name = self.demands[i]
                _refuse(
                    f'{name}: total offer exceeds exact whole-unit storage; increase units.resolution',
                    self.place('demands', int(row), 'rate'),
                    name,
                    rule='range',
                )
        counts = pairs.units(self.q)
        for pos in pairs.leaf_order:
            row = int(pairs.demand[pos])
            i = demand_indices[row]
            expansion = pairs.expansion[pos]
            yield Flow(
                f'd{row:08x}/{expansion:08x}',
                self.demands[i],
                expansion,
                int(pairs.source[pos]),
                int(pairs.target[pos]),
                int(counts[pos]),
                int(columns.priority.value_at(i)),
                meshes[i],
            )

    def _capacity(self, row: int, values: tuple[Fraction, ...]) -> int:
        name = self.request.model.links.identity(row)
        live = set(values) - {Fraction(0)}
        if len(live) > 1:
            _refuse(
                f'{name}: positive capacities that differ by sending end are unsupported',
                self.place('links', row, 'capacity'),
                name,
            )
        value = max(values)
        units = _capacity_units(value, self.q)
        if units < 1:
            _refuse(
                f'{name}: positive capacity {_shown(value)} is below one unit of the '
                f'quantum {_shown(self.q)} (units.resolution)',
                self.place('links', row, 'capacity'),
                name,
                rule='range',
            )
        if units > _MAX_EXACT_COUNTS:
            _refuse(
                f'{name}: positive capacity exceeds Sim’s exact whole-unit range at this resolution',
                self.place('links', row, 'capacity'),
                name,
                rule='range',
            )
        return units

    def _fib(self, node: int, *, missing: SimTime | None = None) -> SimTime:
        model = self.request.model
        column = model.nodes.get_column('fib_update_time')
        if missing is not None and (
            column is None or column.state[node] != nm.State.STATED
        ):
            return missing
        return self.seconds(self.time.fib_update_time(model, node))

    def _spf(self, *, missing: SimTime | None = None) -> SimTime:
        if self.domain is None:
            return 0
        model = self.request.model
        column = model.domains.get_column('spf_delay')
        if missing is not None and (
            column is None or column.state[self.domain] != nm.State.STATED
        ):
            return missing
        return self.seconds(self.time.spf_delay(model, self.domain))

    def require_routing_timers(self, sim: Simulation) -> None:
        """Bind timers only when the runtime schedules the relevant work."""
        igp = sim.pipeline.by_offset[derive.IGP]
        fib = sim.pipeline.by_offset[derive.FIB]

        def spf(state: NetworkState, name: str) -> SimTime:
            if (
                self.domain is None
                or self.open_r
                or not self.igp
                or name == '*'
                or not state.devices[name].config.enabled
            ):
                return 0
            return self._spf()

        def install(state: NetworkState, name: str) -> SimTime:
            if not state.devices[name].config.enabled:
                return 0
            return self._fib(self.node_rows[name])

        igp.delay = spf
        fib.delay = install

    def check_repair(
        self,
        state: NetworkState,
        report: PlacementReport,
        tunnels: TunnelControl | None = None,
    ) -> None:
        network = self.request.network
        facts = (*network.node_local_repair, *network.node_switchover)
        if all(value is not None for value in facts):
            return
        senders = {
            2 * state.links[wire.id].index + side: row
            for wire in self.wires.values()
            for side, row in enumerate((wire.a, wire.b))
        }
        for flow in self.flows:
            if flow.mesh:
                if tunnels is not None:
                    self._check_heads_repair(flow, report, tunnels, senders)
                continue
            for reason, where, amount in report.demands[flow.id].drops:
                if reason != fw.EGRESS_DOWN or not amount:
                    continue
                edge = edge_of_location(where)
                node = self.node_rows.get(where) if edge is None else senders[edge]
                if node is None:
                    continue
                router = self.device_names[node]
                if self.request.network.node_local_repair[node] is not None:
                    continue
                device = state.devices[router]
                fib = device.fibs.get(AddressFamily.IPV4)
                entry = None if fib is None else fib.lookup(self.ips[flow.destination])
                group = None if fib is None or entry is None else fib.group(entry)
                if group is None:
                    continue
                legs, _ = fw.live_legs(_View(state, router), group, AddressFamily.IPV4)
                if len(legs) > 1 and any(
                    device.interfaces[hop.interface].oper.carrier_effective
                    for hop in legs
                ):
                    name = self.nodes[node]
                    _refuse(
                        f'{name}: write local_repair for this affected installed group',
                        self.place('nodes', node, 'local_repair'),
                        name,
                        rule='missing-fact',
                    )

    def _check_heads_repair(
        self,
        flow: Flow,
        report: PlacementReport,
        tunnels: TunnelControl,
        senders: dict[int, int],
    ) -> None:
        """Require the fact that decides whether a head keeps a failed tunnel."""
        for reason, where, amount in report.demands[flow.id].drops:
            edge = edge_of_location(where)
            if reason != fw.EGRESS_DOWN or not amount or edge is None:
                continue
            sender = senders[edge]
            for tunnel, own, others in tunnels.over(flow.mesh, sender, edge):
                field = 'local_repair' if own else 'switchover'
                facts = getattr(self.request.network, f'node_{field}')
                if facts[tunnel.head] is None and (others or not own):
                    name = self.nodes[tunnel.head]
                    _refuse(
                        f'{name}: write {field} for this tunnel head',
                        self.place('nodes', tunnel.head, field),
                        name,
                        rule='missing-fact',
                    )

    def directions(
        self, state: NetworkState, *, all_wires: bool = False
    ) -> Iterator[_DirectedEdge]:
        """Yield the edge index, direction key and wire's configured-side mask.

        Without *all_wires*, only directions that can carry traffic.
        """
        for wire in self.wires.values():
            node = state.links[wire.id]
            for i, (a, b) in enumerate(((wire.a, wire.b), (wire.b, wire.a))):
                if all_wires or (
                    wire.present & (1 << i) and not node.config.excluded & (1 << i)
                ):
                    yield (
                        2 * node.index + i,
                        (wire.name, self.nodes[a], self.nodes[b]),
                        wire.present,
                    )

    def cause(self, pick) -> tuple[dict[str, str | tuple[str, str]], str]:
        _, (name, kind, target) = pick
        if isinstance(target, int):
            table = self.request.model.tables()[kind]
            if kind == 'links':
                return self._link_ref(target), name
            return {kind.removesuffix('s'): table.addresses[target]}, name
        edge = target.selected
        return self._link_ref(edge.link, int(edge.from_)), name

    def _link_ends(self, row: int) -> tuple[int, int]:
        table = self.request.model.links
        a = cast(nm.ReferenceColumn, table.column('end_a'))
        b = cast(nm.ReferenceColumn, table.column('end_b'))
        return int(a.targets[row]), int(b.targets[row])

    def _link_ref(
        self, row: int, sender: int | None = None
    ) -> dict[str, str | tuple[str, str]]:
        name = self.request.model.links.addresses[row]
        ref: dict[str, str | tuple[str, str]] = {'link': name}
        if sender is None and not self.multiple[name]:
            return ref
        a, b = self._link_ends(row)
        if sender is None:
            ref['ends'] = self.nodes[a], self.nodes[b]
        else:
            ref['from'] = self.nodes[sender]
            if self.multiple[name]:
                ref['to'] = self.nodes[b if sender == a else a]
        return ref

    def links_down(self, case: nm.EffectiveTimeCase) -> frozenset[int]:
        """The links that fail by themselves or with a router at an end."""
        nodes = set(case.failures.nodes)
        return frozenset(case.failures.links).union(
            row for row, wire in self.wires.items() if nodes & {wire.a, wire.b}
        )

    def tunnel_record(self, tunnel: nm.Tunnel) -> dict[str, nm.RecordValue]:
        assert self.request.controller is not None
        domain = self.request.model.domains.addresses[self.request.controller.domain]
        return {
            'mesh': f'{domain}/{tunnel.mesh}',
            'head': self.nodes[tunnel.head],
            'tail': self.nodes[tunnel.tail],
            'links': tuple(self._link_ref(link) for link in tunnel.links),
            'weight': tunnel.weight,
        }

    def _targets(self, nodes, links, edges) -> dict[str, object]:
        return {
            'nodes': tuple(self.nodes[node] for node in nodes),
            'links': tuple(
                self._link_ref(row) for row in links if self.forwards.value_at(row)
            ),
            'edges': tuple(self._link_ref(row, node) for row, node in edges),
        }

    def case_change(
        self, before: nm.EffectiveTimeCase, after: nm.EffectiveTimeCase
    ) -> dict[str, object]:
        # Each batch shares one before/after effective transition.
        change: dict[str, object] = {}
        old, new = before.failures, after.failures
        if old != new:
            if (old.nodes, old.links, old.edges) != (
                new.nodes,
                new.links,
                new.edges,
            ):
                change['down'] = self._targets(new.nodes, new.links, new.edges)
            if old.circuits != new.circuits:
                change['circuits'] = tuple(
                    {
                        'link': self._link_ref(row),
                        'carrier': self.request.model.physical.addresses[carrier],
                        'down': count,
                    }
                    for row, carrier, count in new.circuits
                )
            if (old.drop_nodes, old.drop_links, old.drop_edges) != (
                new.drop_nodes,
                new.drop_links,
                new.drop_edges,
            ):
                change['drop'] = self._targets(
                    new.drop_nodes, new.drop_links, new.drop_edges
                )
        old_drains, drains = before.drains, after.drains
        if (old_drains.exclude, old_drains.soft) != (drains.exclude, drains.soft):
            change['drained'] = {
                name: self._targets(state.nodes, state.links, state.edges)
                for name, state in (('hard', drains.exclude), ('soft', drains.soft))
            }
        return change

    def schedule(
        self,
        sim: Simulation,
        timed: nm.TimedRun,
        state: int,
        gate: Gate | None,
        tunnels: TunnelControl | None = None,
    ) -> _Schedule:
        return _Schedule(self, sim, timed, state, gate, tunnels)

    def forget(
        self,
        returning: Iterable[int],
        sim: Simulation,
        tunnels: TunnelControl | None = None,
    ) -> None:
        """Restart protocol agents on routers that come back after a neighbour noticed their failure.

        Such a router has lost its forwarding table and its groups of tunnels
        too. A failure that nobody
        noticed erases neither the table nor the sessions.
        """
        for node in sorted(returning):
            name = self.device_names[node]
            device = sim.state.devices.get(name)
            if device is not None and device.oper.failure_reported:
                for agent in sorted(device.agents):
                    sim.agents.reset_agent(name, agent, purge=True)
                if tunnels is not None:
                    tunnels.forget(node)

    def apply(self, case: nm.EffectiveTimeCase, network: Network) -> None:
        failures, drains = case.failures, case.drains
        if any(row in self.wires for row, _ in failures.edges):
            row, _ = next(pair for pair in failures.edges if pair[0] in self.wires)
            name = self.request.model.links.identity(row)
            _refuse(
                f'{name}: a directional down fault cannot be reported by Sim’s carrier',
                self.place('links', row),
                name,
            )
        down_nodes, drop_nodes = set(failures.nodes), set(failures.drop_nodes)
        hard_nodes, marks = set(drains.exclude.nodes), set(drains.last_resort.nodes)
        prefix = dict(drains.prefix_metric)
        prepend: dict[int, int] = {}
        port_prepend: dict[tuple[int, int], int] = {}
        if self.bgp is not None:
            prepend.update(drains.as_path_prepend)
            port_prepend.update(
                ((row, node), n) for row, node, n in drains.link_as_path_prepend
            )
        down_links = set(failures.links)
        dropped = set(failures.drop_edges)
        drop_links = set(failures.drop_links)
        excluded = set(drains.exclude.edges)
        hard_links = set(drains.exclude.links)
        last = set(drains.last_resort.edges)
        last_links = set(drains.last_resort.links)
        metrics = {(row, node): metric for row, node, metric in drains.metric}
        remaining = nm.case_capacities(self.request, failures.circuits)
        with network.batch():
            for node in self.router_rows:
                device = network.device(self.device_names[node])
                device.configure(
                    enabled=node not in down_nodes,
                    dropped=node in drop_nodes,
                    excluded=node in hard_nodes,
                    last_resort=node in marks,
                    drain_metric=prefix.get(node, 0),
                    as_path_prepend=prepend.get(node, 0),
                )
            for row, wire in self.wires.items():
                link = network.link(wire.id)
                if row in down_links:
                    link.fail()
                else:
                    link.restore()
                capacity = remaining.get(row)
                count = (
                    wire.capacity
                    if capacity is None
                    else self._capacity(
                        row,
                        tuple(
                            map(
                                Fraction,
                                capacity
                                if isinstance(capacity, tuple)
                                else (capacity,),
                            )
                        ),
                    )
                )
                sides = ((row, wire.a), (row, wire.b))
                if self.open_r and not wire.external:
                    # Model has already summed the node and link increments.
                    for side, base in zip(sides, wire.metrics, strict=True):
                        port = network.device(self.device_names[side[1]]).interface(
                            wire.port
                        )
                        port.configure(metric=metrics.get(side, base))
                for side in sides if wire.external else ():
                    port = network.device(self.device_names[side[1]]).interface(
                        wire.port
                    )
                    port.configure(as_path_prepend=port_prepend.get(side, 0))

                def mask(whole, sides_set, row=row, sides=sides):
                    return (
                        3
                        if row in whole
                        else sum(
                            1 << i for i, side in enumerate(sides) if side in sides_set
                        )
                    )

                link.configure(
                    capacity=count,
                    excluded=(3 ^ wire.present) | mask(hard_links, excluded),
                    dropped=mask(drop_links, dropped),
                    last_resort=mask(last_links, last),
                    # The module gives final costs, including the node's hike.
                    # Native IGP takes the max of the node and link increments.
                    drain_metrics=tuple(
                        metrics[side] - base if side in metrics else 0
                        for side, base in zip(sides, wire.metrics, strict=True)
                    ),
                )


_AuthoredInterval = tuple[nm.Number, nm.Number] | None


def _drop_episodes(
    groups: Iterable[list[tuple[nm.TimedFault, _AuthoredInterval]]],
) -> Iterator[tuple[nm.TimedFault, _AuthoredInterval]]:
    """Merge a bound drop target's intervals before arming its monitor."""
    for faults in groups:
        faults.sort(
            key=lambda item: (
                item[0].start,
                item[0].end,
                nm.address_order(item[0].causes[0][1][0]),
            )
        )
        episode, origin = faults[0]
        for fault, authored in faults[1:]:
            if episode.end < fault.start:
                yield episode, origin
                episode, origin = fault, authored
            elif episode.end < fault.end:
                episode = replace(episode, end=fault.end)
        yield episode, origin


@dataclass(frozen=True, slots=True)
class _Decision:
    work: WorkId
    reason: str | None = None
    visible: bool = True

    @property
    def kind(self) -> str:
        return 'task_start' if self.reason is None else 'task_wait'


class _Schedule:
    """Combine bound faults, mitigation and work on one exact model clock."""

    def __init__(
        self,
        model: ModelNetwork,
        sim: Simulation,
        run: nm.TimedRun,
        state: int,
        gate: Gate | None,
        tunnels: TunnelControl | None = None,
    ) -> None:
        self.model, self.sim, self.gate = model, sim, gate
        self.tunnels = tunnels
        self.resolver = nm.TimeCaseResolver(model.request.model)
        # The module makes every case, the empty one included, so each carries
        # the producing model's identity.
        self.case = self.resolver.resolve(())
        self.events: list[Event] = []
        self.changed_at: SimTime | None = None
        self.active: dict[int, nm.TimedFault] = {}
        self.monitors: dict[int, nm.TimedFault] = {}
        self.changes: dict[
            Fraction, list[tuple[str, int, nm.TimedFault, _AuthoredInterval]]
        ] = defaultdict(list)
        self.queued: set[Fraction] = set()
        self.horizon = Fraction(model.time.horizon)
        self.tasks: dict[WorkId, nm.TimedTask] = {}
        self.questions: dict[str, tuple[str, ...]] = {}
        slots: dict[WorkId, WorkSlot] = {}
        order = {}
        alone = model.request.states[state].tasks[0] if model.time.task_alone else None
        for plan in model.time.maintenance:
            self.questions[plan.name] = plan.gate
            windows = plan.windows
            if windows is not None:
                for start, _ in windows:
                    self._queue(Fraction(start))
            for i, task in enumerate(plan.tasks):
                if alone is not None and task.identity != alone:
                    continue
                key = plan.name, str(i)
                self.tasks[key] = task
                slots[key] = WorkSlot(
                    Fraction(task.duration),
                    windows,
                    tuple(
                        (str(j), groups[i], cap)
                        for j, (cap, groups) in enumerate(plan.limits)
                    ),
                )
                rank = tuple(takewhile(lambda part: part is not None, task.rank))
                order[key] = (
                    not rank,
                    _rank_key(cast(tuple, rank)),
                    nm.address_order(plan.name),
                    i,
                )
        self.admission = PlanAdmission(slots, sorted(slots, key=order.__getitem__))
        self.gated = any(self.questions.values())
        if self.tasks:
            self._queue(Fraction(0))
        monitored: dict[
            tuple[object, ...], list[tuple[nm.TimedFault, _AuthoredInterval]]
        ] = defaultdict(list)
        faults = (
            run.initial,
            *model.time.outages,
            *run.process_faults(model.request.model, model.time),
        )
        horizon = self.horizon
        for i, fault in enumerate(faults):
            start, end = Fraction(fault.start), Fraction(fault.end)
            if not fault.causes or start == end or start >= horizon:
                continue
            authored = (
                (fault.start, fault.end) if 0 < i <= len(model.time.outages) else None
            )
            self.changes[start].append(('start', i, fault, authored))
            if end < horizon:
                self.changes[end].append(('end', i, fault, authored))
            for pick in fault.causes:
                effect, (_, kind, target) = pick
                if effect == 'drop':
                    # Use the bound target, not the authored failure name.
                    monitored[kind, target, fault.expand_groups].append(
                        (replace(fault, causes=(pick,)), authored)
                    )
        for i, (episode, authored) in enumerate(_drop_episodes(monitored.values())):
            delay = self.resolver.mitigation_time(episode, 0)
            if isinstance(delay, str):
                continue
            due = Fraction(episode.start) + Fraction(delay)
            if due < min(Fraction(episode.end), horizon):
                self.changes[due].append(('mitigate', i, episode, authored))
                if episode.end < horizon:
                    self.changes[Fraction(episode.end)].append(
                        ('release', i, episode, authored)
                    )
        for instant in sorted(self.changes):
            self._queue(instant)

    def _queue(self, instant: Fraction) -> None:
        if instant < self.horizon and instant not in self.queued:
            self.queued.add(instant)
            self.sim.at(self.model.seconds(instant), lambda: self._advance(instant))

    def _resolved(
        self,
        extra: tuple[nm.TimedTask, ...] = (),
        *,
        unapplied: set[WorkId] | None = None,
    ) -> nm.EffectiveTimeCase:
        active = (
            self.tasks[key]
            for key in self.admission.running
            if unapplied is None or key not in unapplied
        )
        return self.resolver.resolve(
            self.active.values(),
            tasks=(*active, *extra),
            mitigations=self.monitors.values(),
        )

    def _transition(
        self,
        extra: tuple[nm.TimedTask, ...] = (),
        *,
        unapplied: set[WorkId] | None = None,
    ) -> dict[str, object]:
        new = self._resolved(extra, unapplied=unapplied)
        diff = self.model.case_change(self.case, new)
        # Cases that differ only in tasks or causes configure the same network.
        if diff:
            self.model.forget(
                set(self.case.failures.nodes).difference(new.failures.nodes),
                self.sim,
                self.tunnels,
            )
            self.model.apply(new, self.sim.network)
            self.changed_at = self.sim.env.now
        # A gate resolves its failures with the causes, so keep the current ones.
        self.case = new
        return diff

    def _change_rows(self, instant, subjects, diff) -> None:
        position = self._position(instant)
        for i, (element, kind, cause) in enumerate(subjects):
            self.events.append(
                Event(
                    instant,
                    position + i,
                    element,
                    kind,
                    cause,
                    diff,
                    batch=position if i else None,
                )
            )

    def _position(self, instant: Fraction) -> int:
        return (
            self.events[-1].position + 1
            if self.events and self.events[-1].instant == instant
            else 1
        )

    def _faults(self, batch, instant) -> None:
        causes = []
        for action, index, fault, authored in batch:
            if action == 'start':
                self.active[index] = fault
            elif action == 'end':
                del self.active[index]
            elif action == 'mitigate':
                self.monitors[index] = fault
            else:
                del self.monitors[index]
            if action == 'mitigate':
                kind = 'mitigation_start'
            elif action == 'release':
                kind = 'mitigation_end'
            elif authored is not None:
                kind = 'outage_start' if action == 'start' else 'outage_end'
            else:
                kind = 'failed' if action == 'start' else 'repaired'
            for pick in fault.causes:
                element, name = self.model.cause(pick)
                cause: nm.RecordValue = name
                if authored is not None:
                    cause = {
                        'cause': {
                            'failure': name,
                            'effect': pick[0],
                            'element': element,
                        },
                        'interval': authored,
                    }
                bounds = authored if authored is not None else (fault.start, fault.end)
                causes.append((element, kind, name, *bounds, cause))
        before = self.case
        diff = self._transition()
        causes.sort(
            key=lambda item: (
                tuple(
                    nm.address_order(name)
                    for value in item[0].values()
                    for name in ((value,) if isinstance(value, str) else value)
                ),
                tuple(item[0]),
                item[1],
                nm.address_order(item[2]),
                item[3],
                item[4],
            )
        )
        self._change_rows(
            instant,
            ((element, kind, cause) for element, kind, _, _, _, cause in causes),
            diff,
        )
        if self.tunnels is not None:
            down = (self.model.links_down(case) for case in (before, self.case))
            for tunnel, link in self.tunnels.broken(*down):
                self.events.append(
                    Event(
                        instant,
                        self._position(instant),
                        {'tunnel': self.model.tunnel_record(tunnel)},
                        'tunnel_down',
                        self.model._link_ref(link),
                    )
                )

    def installed(self, instant: Fraction, cycle: Installed) -> None:
        """Record that a cycle of the controller is in the routers."""
        assert self.model.request.controller is not None
        domains = self.model.request.model.domains
        name = domains.addresses[self.model.request.controller.domain]
        self.events.append(
            Event(
                instant,
                self._position(instant),
                {'domain': name},
                'tunnels_installed',
                None,
                installed={
                    'cycle': cycle.cycle,
                    'read': cycle.read,
                    'removed': tuple(map(self.model.tunnel_record, cycle.removed)),
                    'added': tuple(map(self.model.tunnel_record, cycle.added)),
                },
            )
        )

    def _check_gates(
        self,
        instant: Fraction,
        key: WorkId | None,
        admitted: list[nm.TimedTask],
    ) -> Mapping[str, nm.RecordValue] | None:
        questions = {
            question
            for plan, _ in self.admission.running
            for question in self.questions[plan]
        }
        if key is not None:
            questions.update(self.questions[key[0]])
        if not questions:
            return None
        assert self.gate is not None
        candidate = None if key is None else self.tasks[key]
        effect = (
            None
            if candidate is None
            else self.resolver.resolve((), tasks=(candidate,)).drains
        )
        proposed = self.case if candidate is None else self._resolved((candidate,))
        names = tuple(sorted(questions, key=nm.address_order))
        try:
            checks = self.gate(
                GateRequest(
                    names,
                    instant,
                    self.case,
                    tuple(admitted),
                    candidate,
                    effect,
                    proposed,
                )
            )
        except Exception as error:
            raise CallbackError(error) from error
        if not isinstance(checks, tuple):
            raise TypeError(f'gate {names!r} must return a GateResult tuple')
        if not checks:
            return None
        reason = {
            key: _copy_record(value) for key, value in nm.gate_reason(checks).items()
        }
        for check in checks:
            if check['question'] not in questions:
                raise ValueError(
                    f'gate callback reported unrequested question {check["question"]!r}'
                )
        if any('kind' in check for check in checks):
            raise GateStopped(reason)
        return reason

    def _event_order(self, key: WorkId, kind: str) -> tuple[object, ...]:
        plan, *target = nm.task_order(self.tasks[key].identity)
        return (*target, kind, plan)

    def _ready_order(self, decisions: list[_Decision]) -> Iterator[_Decision]:
        """Keep each bucket's decisions in trial order, merging ready observations."""
        followers: list[list[int]] = [[] for _ in decisions]
        needed: list[int] = []
        previous: dict[LimitBucket, int] = {}
        order = [self._event_order(item.work, item.kind) for item in decisions]
        for i, decision in enumerate(decisions):
            groups = self.admission.competition[decision.work]
            parents = {previous[group] for group in groups if group in previous}
            for parent in parents:
                followers[parent].append(i)
            needed.append(len(parents))
            for group in groups:
                previous[group] = i
        ready = [(order[i], i) for i, count in enumerate(needed) if not count]
        heapify(ready)
        while ready:
            _, i = heappop(ready)
            yield decisions[i]
            for follower in followers[i]:
                needed[follower] -= 1
                if needed[follower] == 0:
                    heappush(ready, (order[follower], follower))

    def _wait_row(
        self, instant: Fraction, key: WorkId, reason: str, details: object = None
    ) -> None:
        evidence = (
            cast(Mapping[str, nm.RecordValue], details)
            if reason == 'gate'
            else {'kind': reason}
        )
        self.events.append(
            Event(
                instant,
                self._position(instant),
                {'task': self.tasks[key].identity},
                'task_wait',
                key[0],
                reason=evidence,
            )
        )

    def _publish_decisions(self, instant: Fraction, decisions: list[_Decision]) -> None:
        unapplied = {item.work for item in decisions if item.reason is None}
        starts: list[WorkId] = []
        groups: set[LimitBucket] = set()

        def flush() -> None:
            if starts:
                unapplied.difference_update(starts)
                self._change_rows(
                    instant,
                    (
                        ({'task': self.tasks[key].identity}, 'task_start', key[0])
                        for key in starts
                    ),
                    self._transition(unapplied=unapplied),
                )
                starts.clear()
                groups.clear()

        for decision in self._ready_order(decisions):
            key, reason = decision.work, decision.reason
            if reason is not None:
                # A suppressed repeat wait is still an admission decision.
                flush()
                if decision.visible:
                    self._wait_row(instant, key, reason)
            else:
                competition = self.admission.competition[key]
                if not groups.isdisjoint(competition):
                    flush()
                starts.append(key)
                groups.update(competition)
        flush()

    def _advance(self, instant: Fraction) -> None:
        self.queued.remove(instant)
        ended = self.admission.end(instant)
        if ended:
            self._change_rows(
                instant,
                (
                    ({'task': self.tasks[key].identity}, 'task_end', key[0])
                    for key in sorted(
                        ended, key=lambda key: self._event_order(key, 'task_end')
                    )
                ),
                self._transition(),
            )
        if batch := self.changes.pop(instant, None):
            self._faults(batch, instant)
        if not (self.admission.pending or self.admission.running):
            return
        admitted: list[nm.TimedTask] = []
        decisions: list[_Decision] = []

        def start(key: WorkId, end: SimTime) -> None:
            if self.gated:
                task = self.tasks[key]
                admitted.append(task)
                self._change_rows(
                    instant,
                    (({'task': task.identity}, 'task_start', key[0]),),
                    self._transition((task,)),
                )
            else:
                decisions.append(_Decision(key))
            self._queue(Fraction(end))

        def wait(key: WorkId, reason: str, details: object, visible: bool) -> None:
            if self.gated:
                if visible:
                    self._wait_row(instant, key, reason, details)
            else:
                decisions.append(_Decision(key, reason, visible))

        self.admission.start(
            instant,
            lambda key: self._check_gates(instant, key, admitted),
            start,
            wait,
        )
        self._publish_decisions(instant, decisions)

    def visible_events(self, end: Fraction, *, complete: bool) -> tuple[Event, ...]:
        rows = [event for event in self.events if event.instant < end]
        if complete:
            terminal = []
            for key in self.tasks:
                status = self.admission.status_at(key, end)
                if status != 'complete':
                    kind = (
                        'task_never_started'
                        if status == 'never_started'
                        else 'task_still_running'
                    )
                    terminal.append((key, kind))
            terminal.sort(key=lambda item: self._event_order(*item))
            rows.extend(
                Event(end, position, {'task': self.tasks[key].identity}, kind, key[0])
                for position, (key, kind) in enumerate(terminal, 1)
            )
        return tuple(rows)


def capture_record(
    model: ModelNetwork,
    sim: Simulation,
    case: nm.EffectiveTimeCase,
    instant: SimTime,
    digest: str,
) -> tuple[dict[str, object] | None, str | None]:
    """Return the recorded table installed at *instant*, or why there is none."""

    def link_selection(row: int, sender: int | None = None) -> dict[str, str]:
        name = model.request.model.links.addresses[row]
        if sender is None:
            return {'links': name}
        a, b = model._link_ends(row)
        return {
            'links': name,
            'from': model.nodes[sender],
            'to': model.nodes[b if sender == a else a],
        }

    capture = sim.timeline.forwarding_at(instant)
    if capture.snapshot is None:
        return None, capture.reason
    state = capture.snapshot
    if model.domain is None or not model.flows:
        return None, 'no_forwarding'
    if model.meshes:  # a table has next hops only, not tunnels
        return None, 'unsupported_capture_action'
    if (
        case.drains.exclude.nodes
        or case.drains.exclude.links
        or case.drains.exclude.edges
    ):
        return None, 'unsupported_capture_action'
    if case.failures.drop_nodes or case.failures.drop_links or case.failures.drop_edges:
        return None, 'capture_has_delivery_only_drop'
    domain = model.request.model.domains.addresses[model.domain]
    destinations = sorted({flow.destination for flow in model.flows})
    rows = []
    for node in model.router_rows:
        name = model.device_names[node]
        device = state.devices[name]
        fib = device.fibs.get(AddressFamily.IPV4)
        for dest in destinations:
            row: dict[str, object] = {
                'node': model.nodes[node],
                'domain': domain,
                'destination': model.nodes[dest],
            }
            if node == dest:
                row['action'] = 'receive'
            elif fib is None or (entry := fib.lookup(model.ips[dest])) is None:
                row['action'] = 'drop'
            elif entry.action != fw.FORWARD or (group := fib.group(entry)) is None:
                return None, 'unsupported_capture_action'
            else:
                legs, weights = fw.live_legs(
                    _View(state, name), group, AddressFamily.IPV4
                )
                hops = []
                for hop, weight in zip(legs, weights, strict=True):
                    interface = device.interfaces[hop.interface]
                    wire = model.wire_ids[interface.link]
                    native = state.links[wire.id]
                    if (
                        device.config.local_repair
                        and not native.oper.state
                        and interface.oper.carrier_effective
                    ):
                        return None, 'local_detection_pending'
                    record: dict[str, object] = {'link': wire.name, 'weight': weight}
                    if wire.expanded:
                        peer = wire.b if wire.a == node else wire.a
                        record.update(
                            {'from': model.nodes[node], 'to': model.nodes[peer]}
                        )
                    hops.append(record)
                row['next_hops'] = hops
            rows.append(row)
    offers = [
        {
            'demand': flow.demand,
            'expansion': flow.expansion,
            'sources': [{'node': model.nodes[flow.source], 'units': flow.units}],
        }
        for flow in model.flows
    ]
    failed = case.failures
    down: list[object] = [{'nodes': model.nodes[row]} for row in failed.nodes]
    if any(
        model.multiple[model.request.model.links.addresses[row]] for row in failed.links
    ):
        return None, 'expanded_wire_capture_condition'
    down.extend(link_selection(row) for row in failed.links)
    if failed.edges or failed.circuits:
        return None, 'unsupported_capture_action'
    soft = case.drains.soft
    recording_case: dict[str, object] = {}
    if down:
        recording_case['down'] = down
    drains = [{'nodes': model.nodes[row]} for row in soft.nodes]
    for wire_row in soft.links:
        if model.multiple[model.request.model.links.addresses[wire_row]]:
            # A whole expanded wire is named by its two directed selections.
            for sender in model._link_ends(wire_row):
                drains.append(link_selection(wire_row, sender))
        else:
            drains.append(link_selection(wire_row))
    drains.extend(link_selection(row, sender) for row, sender in soft.edges)
    if drains:
        recording_case['drain'] = {'soft': drains}
    record = {
        'model': {'digest': digest, 'producer': 'netlab-sim'},
        'offers': {'q': str(model.q), 'rows': offers},
        'forwarding': rows,
        **({'case': recording_case} if recording_case else {}),
    }
    return record, None
