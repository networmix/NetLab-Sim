"""Translate bound model rows to simulation entities and recorded table rows."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator
from copy import copy
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import cached_property
from heapq import heapify, heappop, heappush
from ipaddress import IPv4Address, IPv6Address
from math import ceil
from typing import TYPE_CHECKING, NoReturn, cast

import netlab_model as nm  # pyright: ignore[reportMissingImports]

from netlab_sim._admission import Contention
from netlab_sim._agents import (
    BgpAgent,
    BgpConfig,
    OpenRAgent,
    OpenRConfig,
    TunnelSteering,
)
from netlab_sim._agents.open_r import TimerError
from netlab_sim._base.core import Call, SimTime
from netlab_sim._campaigns import Campaigns, ValueFaults
from netlab_sim._changes import Batch, Changes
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
from netlab_sim._operations import Action, Gate, Operations
from netlab_sim._runtime.steps import Cause
from netlab_sim.bgp import tunnel_pairs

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
    rule: str = 'not-implemented',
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
    """Its record makes several links of this name."""
    metrics: tuple[int, ...]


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
    phase: int | None = None
    breaches: tuple[dict[str, nm.RecordValue], ...] = ()
    details: dict | None = None
    work_effect: str | None = None


def _place(model: nm.Model, kind: str, row: int, field: str) -> nm.Place:
    table = model.tables()[kind]
    col = table.get_column(field)
    if col is not None and int(col.place[row]) >= 0:
        return model.place(int(col.place[row]))
    base = model.place(int(table.column('address').place[row]))
    return nm.Place(base.source, base.line, base.column, (*base.key_path, field))


def require_gate(request: nm.Request, gate: Gate | None) -> None:
    if gate is None and request.time is not None and not request.time.task_alone:
        model = request.model
        for plan in request.time.maintenance:
            if plan.gate:
                row = model.maintenance.row(plan.name)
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
            'questions', model.questions.row(request.question)
        )
        self.scale = 1000 if self.time.unit == 'ms' else 1
        self.forwards = request.model.links.column('forwards')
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
        self.terminals: dict[int, int] = {}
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
        # A run can roll back to any installed nominal. Check each
        # campaign assignment before constructing a live network.
        for campaign in self.time.campaigns:
            for index, value in campaign.set:
                field = self.time.fields[index]
                if field.name == 'capacity':
                    rate = Fraction(cast(nm.Number, field.values[value]))
                    for target in campaign.targets:
                        self._capacity(self.time.targets[target].row, (rate,))
        igp_links = None if self.bgp is None else frozenset(self.bgp.igp_links)
        self.igp = igp_links is None or bool(igp_links)
        self.flows = tuple(self._flows())
        self.borders: frozenset[int] = frozenset()
        """The routers with an eBGP session, where traffic can enter or leave an AS."""
        self.tunnel_pairs = self._tunnel_pairs()
        self._check_heads()
        self.ports: dict[str, Wire] = {}
        native = self.network = Network(q=1, admission=self.admission)
        native.lsp_units = nm.lsp_units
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
                if not all(capacities) and (
                    external or self.open_r or self.bgp is not None and any(capacities)
                ):
                    protocol = 'BGP' if self.bgp is not None else 'Open/R'
                    _refuse(
                        f'{name}: NetLab-Sim needs capacity in both directions under {protocol}; '
                        'give the link capacity in both directions or remove it',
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
                    'ends' in model.links.reference(row),
                    tuple(max(1, metric) for metric in metrics),
                )
                self.ports[interface] = wires[row]
            self.install_flows(native, self.flows)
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
        timers = {
            key: self.seconds(value)
            for key, value in self.time.open_r_timers(
                self.request.model, self.domain
            ).items()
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

    def address(self, destination: int, mesh: int) -> int:
        """Where traffic to a router goes. In a mesh it has an address of its own."""
        return _TUNNELED + destination if mesh else self.ips[destination]

    @staticmethod
    def endpoint(node: int) -> int:
        """The IPv6 address that ends the tunnels to a router."""
        return _TUNNEL_END + node

    @staticmethod
    def tail(endpoint: int) -> int:
        """The router at which the tunnels to an endpoint end."""
        return endpoint - _TUNNEL_END

    def mesh_name(self, mesh: int) -> str:
        assert self.request.controller is not None
        domains = self.request.model.domains
        domain = domains.addresses[self.request.controller.domain]
        return f'{domain}/{self.meshes[mesh - 1]}'

    def far_end(self, link: int, node: int) -> int:
        wire = self.wires[link]
        return wire.b if node == wire.a else wire.a

    @cached_property
    def _incident_wires(self) -> dict[int, list[int]]:
        rows: dict[int, list[int]] = defaultdict(list)
        for row, wire in self.wires.items():
            rows[wire.a].append(row)
            rows[wire.b].append(row)
        return rows

    def affected_wires(
        self, nodes: set[int], links: set[int]
    ) -> Iterator[tuple[int, Wire]]:
        """Visit changed physical wires and wires incident on changed nodes."""
        rows = links.union(
            row for node in nodes for row in self._incident_wires.get(node, ())
        )
        for row in rows:
            if (wire := self.wires.get(row)) is not None:
                yield row, wire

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
        external = tuple(
            (int(a), int(b))
            for a, b, link in zip(
                sessions.a.tolist(),
                sessions.b.tolist(),
                sessions.link.tolist(),
                strict=True,
            )
            if link >= 0
        )
        self.borders = frozenset(node for pair in external for node in pair)
        return tunnel_pairs(self.bgp.part, external, ends)

    def _add_tunnel_ends(self, native: Network) -> None:
        """Give every router the addresses and SIDs that tunnels are made of."""
        for node in self.router_rows:
            device = native.device(self.device_names[node])
            second = f'{IPv4Address(_TUNNEL_LOOPBACK + node)}/32'
            end = f'{IPv6Address(self.endpoint(node))}/128'
            device.add_loopback('tunnels', ipv4=(second,), ipv6=(end,))
            device.add_locator(
                'tunnels', structure=sr.F3216_GIB, node_id=node + 1, check=False
            )
            terminal = device.add_local_sid(
                sr.END_DT46, structure=sr.F3216_TERMINAL, check=False
            )
            self.terminals[node] = terminal.sid
        for wire in self.wires.values():
            for node in () if wire.external else (wire.a, wire.b):
                native.device(self.device_names[node]).add_local_sid(
                    sr.END_X,
                    interface=wire.port,
                    structure=sr.F3216_LIB,
                    flavors=sr.NEXT_CSID,
                    persistent=True,
                    check=False,
                )
        sr.require_valid(native.state)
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
        assert bgp.decision_delay is not None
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
            ends[bgp.part[node]][_TUNNEL_LOOPBACK + node] = self.endpoint(node)
        tables = {part: PMap(sorted(rows.items())) for part, rows in ends.items()}
        for node in self.router_rows:
            config = BgpConfig(
                asn=bgp.asn[node],
                loopback=self.ips[node],
                ports=tuple(port for _, port in sorted(ports[node])),
                mesh=tuple(self.ips[far] for far in sorted(mesh[node])),
                multipath=self.multipath,
                own_only=node in bgp.own_only,
                allowas_in=bgp.allowas_in[node],
                drain_asn=bgp.drain_asn,
                decision_delay=self.seconds(bgp.decision_delay),
                tunnels=TunnelSteering(
                    _TUNNEL_LOOPBACK + node,
                    prefixes,
                    tables[bgp.part[node]],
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
        # NetLab-Model checks the reporting routers when it binds each
        # effective case.
        column = self.request.model.nodes.get_column('detection_time')
        if column is None or column.state[node] != nm.State.STATED:
            return 0
        return self.seconds(self.time.detection_time(self.request.model, node))

    def _routing(self) -> int | None:
        model, network = self.request.model, self.request.network
        domains = network.routing_domains
        if len(domains) > 1:
            names = tuple(model.domains.addresses[domain.row] for domain in domains)
            _refuse(
                f'NetLab-Sim supports one routing domain. Found {", ".join(names)}',
                tuple(self.place('domains', domain.row) for domain in domains),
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
            supported = {
                'allocation': 'weighted' if self.weights is not None else 'equal',
                'edge_weights': selected,
                'source_allocation': 'equal',
                'multipath': True,
                'parallel_edges': True,
                'tie_break': 'fewer_hops',
            }
            self.open_r = (
                forwarding.routing == 'open_r'
                or forwarding.options.get('igp') == 'open_r'
            )
            if forwarding.routing == 'bgp':
                self.bgp = self.request.bgp
                self.multipath = bool(forwarding.options['multipath'])
                supported.update(
                    igp='open_r' if self.open_r else 'shortest_paths',
                    multipath=self.multipath,
                )
            for field, value in forwarding.options.items():
                if field not in supported or value != supported[field]:
                    _refuse(
                        f'{name}: unsupported forwarding option {field}={value!r}',
                        forwarding.place((field,)),
                        name,
                    )
        for domain in domains:
            outside = set(map(int, network.leaves)) - set(domain.nodes)
            if outside:
                names = tuple(self.nodes[node] for node in sorted(outside))
                _refuse(
                    f'NetLab-Sim cannot route outside the single routing domain: {", ".join(names)}',
                    self.place('domains', domain.row),
                    *names,
                )
            return domain.row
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
                f'{plan}: maintenance beside meshes needs Open/R as the IGP: write '
                'routing: open_r, or igp: open_r under routing: bgp',
                self.place('maintenance', model.maintenance.row(plan)),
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
            'NetLab-Sim cannot limit traffic, which admission: controlled requires here: '
            f'demands {", ".join(demands)} of priority {tied.priority} exceed the capacity '
            f'left on {name} from {sender}. Write admission: none to send the whole offer',
            self.place('links', wire.row, 'capacity'),
            name,
            sender,
            *demands,
        )

    def _demand_names(self, claims: tuple[str, ...]) -> tuple[str, ...]:
        mapping = {flow.id: flow.demand for flow in self.flows}
        return tuple(sorted({mapping[claim] for claim in claims}, key=nm.address_order))

    def sharing_refusal(self, error: SharingDidNotSettle) -> NoReturn:
        model = self.request.model
        demands = self._demand_names(error.claims)
        senders = [
            (model.links.identity(wire.row), wire.row, self.nodes[end])
            for edge, link in error.links
            for wire in (self.wire_ids[link],)
            for end in (wire.b if edge % 2 else wire.a,)
        ]
        wires = sorted({row for _, row, _ in senders})
        names = tuple(model.links.identity(row) for row in wires)
        places = tuple(self.place('links', row, 'capacity') for row in wires) + tuple(
            self.place('demands', row) for row in map(int, model.demands.rows(demands))
        )
        when = 'before time zero'
        if error.at is not None and error.at >= 0:
            when = f'at {self.offset(error.at)} {self.time.unit}'
        rounds = (
            'the rounds of the loss rule alternate between states'
            if error.rounds is None
            else f'{error.rounds} rounds of the loss rule were not enough'
        )
        _refuse(
            f'Capacity sharing did not settle {when} at priority {error.priority} for '
            f'demands {", ".join(demands)} on links '
            f'{", ".join(f"{name} from {node}" for name, _, node in senders)}. What each '
            f'of them loses depends on the others, and {rounds}. Try another `resolution`',
            places,
            *demands,
            *names,
        )

    def loop_refusal(self, error: AmbiguousLoopShares) -> NoReturn:
        router = self.nodes[self.node_rows[error.router]]
        flow = next(flow for flow in self.flows if flow.id == error.demand)
        row = int(self.request.demands.rows[self.demands.index(flow.demand)])
        _refuse(
            f'{router}: NetLab-Sim cannot assign the loop shares of demand {flow.demand!r}: '
            f'{error.reason}',
            self.place('demands', row),
            router,
            flow.demand,
        )

    def _weight(self, row: int, end: int) -> int:
        """Return the weight of a sending direction, one at a router that lists none.

        A direction without an entry also gets one, because routing
        decides later whether it is a next hop. `check_weights` refuses it then.
        """
        if self.weights is None or end not in self.weighted:
            return 1
        value = self.weights.get((row, end))
        if value is None:
            self.unweighted.add((row, end))
            return 1
        return value

    def check_weights(
        self, state: NetworkState, at: SimTime, cases: nm.Cases, case: int
    ) -> None:
        """Check next-hop entries at routers the demand can reach."""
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
                legs, weights = fw.live_legs(
                    _View(state, router), group, AddressFamily.IPV4
                )
                wires = (
                    (self.wire_ids[device.interfaces[hop.interface].link], weight)
                    for hop, weight in zip(legs, weights, strict=True)
                )
                for wire, weight in sorted(wires, key=lambda pair: pair[0].row):
                    if (wire.row, node) in self.unweighted:
                        self._refuse_weight(wire.row, node, at, cases, case)
                    end = wire.b if wire.a == node else wire.a
                    if weight and end not in seen:
                        seen.add(end)
                        pending.append(end)

    def _refuse_weight(
        self, row: int, node: int, at: SimTime, cases: nm.Cases, case: int
    ) -> NoReturn:
        assert self.weights is not None and self.weight_place is not None
        router, links = self.nodes[node], self.request.model.links
        name, link = links.identity(row), links.addresses[row]
        shown = name if 'ends' in links.reference(row) else link
        causes = nm.cause_labels(self.request.model, cases.causes[case])
        down = ', '.join(repr(element) for _, element in causes)
        when = f' at {self.offset(at)} {self.time.unit}'
        when += f' with {down} failed' if down else ''
        _refuse(
            f'router {router!r} has weights but none for its next hop {shown!r}{when}. '
            'Write one',
            self.weight_place,
            router,
            name,
            rule='rule-refused',
        )

    def install_flows(self, native: Network, flows: tuple[Flow, ...]) -> None:
        for flow in flows:
            native.add_demand(
                flow.id,
                self.device_names[flow.source],
                str(IPv4Address(self.address(flow.destination, flow.mesh))),
                flow.units,
                priority=flow.priority,
                dscp=flow.mesh,
            )

    def split_amounts(self, amounts: tuple[nm.Number, ...]) -> tuple[Flow, ...]:
        totals = tuple(ceil(Fraction(amount) / self.q) for amount in amounts)
        return tuple(self._flows(totals))

    def with_amounts(self, amounts: tuple[nm.Number, ...]) -> ModelNetwork:
        """Split one run's offer over the original leaves and fork only its demand."""
        flows = self.split_amounts(amounts)
        if flows == self.flows:
            return self
        bound = copy(self)
        bound.network = self.network.fork()
        bound.flows = flows
        with bound.network.batch():
            bound.install_flows(bound.network, flows)
        return bound

    def _flows(self, totals: tuple[int, ...] | None = None) -> Iterator[Flow]:
        columns = self.request.demands
        pairs = self.request.pairs
        nominal = totals is None
        if totals is None:
            totals = pairs.demand_units(self.q)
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
            zip(columns.rows, totals, pairs.reasons, strict=True)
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
        counts = pairs.units(self.q) if nominal else pairs.split(totals)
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
                f'{name}: positive capacity {nm.number_text(value)} is below one unit of the '
                f'quantum {nm.number_text(self.q)} (units.resolution)',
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
                        f'{name}: a next hop has failed while others remain. Write '
                        'local_repair: true if the router moves to them when it '
                        'detects the failure, false if it waits for routing',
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
        links = self.request.model.links
        if isinstance(target, int):
            table = self.request.model.tables()[kind]
            if kind == 'links':
                return links.reference(target), name
            return {kind.removesuffix('s'): table.addresses[target]}, name
        edge = target.selected
        return links.reference(edge.link, int(edge.from_)), name

    def cause_record(self, pick) -> dict[str, nm.RecordValue]:
        element, name = self.cause(pick)
        return {'failure': name, 'effect': pick[0], 'element': element}

    def links_down(self, case: nm.EffectiveTimeCase) -> frozenset[int]:
        """The links that fail by themselves or with a router at an end."""
        nodes = set(case.failures.nodes)
        return frozenset(case.failures.links).union(
            row for row, wire in self.wires.items() if nodes & {wire.a, wire.b}
        )

    def tunnel_record(self, tunnel: nm.Tunnel) -> dict[str, nm.RecordValue]:
        assert self.request.controller is not None
        model = self.request.model
        domain = model.domains.addresses[self.request.controller.domain]
        return {
            'mesh': f'{domain}/{tunnel.mesh}',
            'head': self.nodes[tunnel.head],
            'tail': self.nodes[tunnel.tail],
            'links': tuple(model.links.reference(link) for link in tunnel.links),
            'lsps': tunnel.lsps,
        }

    def _targets(self, nodes, links, edges) -> dict[str, object]:
        reference = self.request.model.links.reference
        return {
            'nodes': tuple(self.nodes[node] for node in nodes),
            'links': tuple(
                reference(row) for row in links if self.forwards.value_at(row)
            ),
            'edges': tuple(reference(row, node) for row, node in edges),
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
                        'link': self.request.model.links.reference(row),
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
        tunnels: TunnelControl | None,
        indices: tuple[int, int],
    ) -> Schedule:
        return Schedule(self, sim, timed, state, gate, tunnels, indices)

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

    def apply(
        self,
        case: nm.EffectiveTimeCase,
        network: Network,
        flows: tuple[Flow, ...] | None = None,
    ) -> None:
        failures, drains = case.failures, case.drains
        if any(row in self.wires for row, _ in failures.edges):
            row, _ = next(pair for pair in failures.edges if pair[0] in self.wires)
            name = self.request.model.links.identity(row)
            _refuse(
                f'{name}: a directional down fault cannot be reported by Sim’s carrier; '
                'select the whole link for a carrier outage, or use effect: drop '
                'when routing should stay up',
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
        remaining = nm.case_capacities(
            self.request.model,
            self.request.network,
            failures.circuits,
            case.capacities,
        )
        with network.batch():
            if flows is not None:
                self.install_flows(network, flows)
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
                    else self._capacity(row, tuple(map(Fraction, capacity)))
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
                    # NetLab-Model gives final costs that already include the
                    # increment of the node, while the IGP here takes the
                    # larger of the node and link increments.
                    drain_metrics=tuple(
                        metrics[side] - base if side in metrics else 0
                        for side, base in zip(sides, wire.metrics, strict=True)
                    ),
                )


class Schedule:
    """Combine bound faults, group health and work on one exact model clock."""

    def __init__(
        self,
        model: ModelNetwork,
        sim: Simulation,
        run: nm.TimedRun,
        state: int,
        gate: Gate | None,
        tunnels: TunnelControl | None,
        indices: tuple[int, int],
    ) -> None:
        self.model, self.sim, self.gate = model, sim, gate
        self.tunnels = tunnels
        self.resolver = nm.TimeCaseResolver(model.request.model)
        self._fault_effects: nm.FailureEffects | None = None
        # NetLab-Model makes every case, the empty one included, so that each
        # carries the identity of the model it belongs to.
        self.case = self.resolver.resolve(())
        self.events: list[Event] = []
        self.changed_at: SimTime | None = None
        self.active: dict[int, nm.TimedFault] = {}
        # Whether the failure that the run is about has begun.
        self.initial, self.failed = run.initial, False
        self.changes = Changes[nm.TimedFault](
            Fraction(model.time.horizon), self._reserve
        )
        self._flows = model.flows
        self.operations: Operations | None = None
        self.actions: list[tuple[Action, nm.EffectiveTimeCase | None]] = []
        self.competition: dict[tuple, tuple[int, frozenset[int]]] = {}
        campaigns = None
        self.faults = None
        if model.time.campaigns:
            campaigns = Campaigns(
                model.time.campaigns,
                model.time.fields,
                model.request.run_stages(*indices),
            )
            self.faults = ValueFaults(
                model.request.run_value_faults(*indices),
                len(model.time.fields),
                self.changes.horizon,
            )
        if model.time.maintenance or model.time.groups or campaigns:
            alone = (
                model.request.states[state].tasks[0] if model.time.task_alone else None
            )
            self.operations = Operations(
                model.time, self.resolver, alone, gate, self._stage, campaigns
            )
            if (
                not campaigns
                and not model.time.groups
                and not any(
                    p.gate
                    or p.gate_policies
                    or p.max_parallel is not None
                    or any(t.bounds for t in p.tasks)
                    for p in model.time.maintenance
                )
            ):
                for k, task in self.operations.tasks.items():
                    usage = (
                        self.resolver.usage((), ((task, 0),), ())
                        if model.time.limits
                        else ()
                    )
                    self.competition[nm.task_order(task.identity)] = (
                        k,
                        frozenset(i for i, count in enumerate(usage) if count),
                    )
            names = {q for plan in model.time.maintenance for q in plan.gate}
            if names and model.request.next_gate_change(names, 0) is not None:
                self.operations.next_gate_change = model.request.next_gate_change
            self.changes.work('operations', Fraction(0))
        faults = (
            run.initial,
            *model.time.outages,
            *run.process_faults(model.request.model, model.time),
        )
        for i, fault in enumerate(faults):
            authored = 0 < i <= len(model.time.outages)
            self.add_fault(fault, authored=authored)

    def _reserve(self, instant: Fraction) -> Call:
        return self.sim.at(self.model.seconds(instant), lambda: self._advance(instant))

    def add_fault(self, fault: nm.TimedFault, *, authored: bool = False) -> None:
        if fault.causes:
            self.changes.fault(
                fault.start,
                fault.end,
                fault,
                authored=authored,
                known_from=fault.known_from if authored else None,
            )

    def _apply(
        self,
        before: nm.EffectiveTimeCase,
        diff: dict[str, object],
        flows: tuple[Flow, ...] | None = None,
    ) -> None:
        # A nominal change is recorded by task_end.set. It can change
        # placement even when the fault and drain sets are identical.
        if diff or before.capacities != self.case.capacities:
            if self.tunnels is not None:
                self.tunnels.network_changed(before, self.case)
            self.model.forget(
                set(before.failures.nodes).difference(self.case.failures.nodes),
                self.sim,
                self.tunnels,
            )
            self.model.apply(self.case, self.sim.network, flows)
            self.changed_at = self.sim.env.now
        elif flows is not None:
            with self.sim.network.batch():
                self.model.install_flows(self.sim.network, flows)

    def _transition(self, new: nm.EffectiveTimeCase) -> dict[str, object]:
        before, self.case = self.case, new
        return self.model.case_change(before, new)

    def _operation_entities(
        self, before: nm.EffectiveTimeCase, after: nm.EffectiveTimeCase
    ) -> set[object]:
        """The router and port inputs touched by a change of work or drain."""
        old, new = before.failures, after.failures
        old_drain, new_drain = before.drains, after.drains
        down_nodes = set(old.nodes) ^ set(new.nodes)
        nodes = down_nodes | (set(old.drop_nodes) ^ set(new.drop_nodes))
        wires = set(old.links) ^ set(new.links) | (
            set(old.drop_links) ^ set(new.drop_links)
        )
        disabled = set(old.nodes) & set(new.nodes)
        unavailable = set(old.links) & set(new.links)
        edges = set(old.edges) ^ set(new.edges) | (
            set(old.drop_edges) ^ set(new.drop_edges)
        )
        for a, b in (
            (old_drain.exclude, new_drain.exclude),
            (old_drain.last_resort, new_drain.last_resort),
        ):
            nodes.update(set(a.nodes) ^ set(b.nodes))
            wires.update(set(a.links) ^ set(b.links))
            edges.update(set(a.edges) ^ set(b.edges))
        for left, right in (
            (old_drain.prefix_metric, new_drain.prefix_metric),
            (old_drain.as_path_prepend, new_drain.as_path_prepend),
        ):
            nodes.update(row for row, _ in set(left) ^ set(right))
        for left, right in (
            (old_drain.metric, new_drain.metric),
            (old_drain.link_as_path_prepend, new_drain.link_as_path_prepend),
        ):
            edges.update((row, sender) for row, sender, _ in set(left) ^ set(right))
        wires.update(row for row, _, _ in set(old.circuits) ^ set(new.circuits))
        wires.update(row for row, _ in set(before.capacities) ^ set(after.capacities))
        affected = self.model.affected_wires(
            down_nodes, wires.union(row for row, _ in edges)
        )
        ports = {
            (self.model.device_names[sender], wire.port)
            for row, wire in affected
            for sender in (wire.a, wire.b)
            if down_nodes.intersection((wire.a, wire.b))
            or (
                row not in unavailable
                and disabled.isdisjoint((wire.a, wire.b))
                and (row in wires or (row, sender) in edges)
            )
        }
        entities: set[object] = {
            self.model.device_names[node] for node in nodes - disabled
        }
        entities.update(ports)
        return entities

    def _operation_carriers(
        self, before: nm.EffectiveTimeCase, after: nm.EffectiveTimeCase
    ) -> set[object]:
        old, new = before.failures, after.failures
        old_nodes, new_nodes = set(old.nodes), set(new.nodes)
        old_wires, new_wires = set(old.links), set(new.links)
        nodes = old_nodes ^ new_nodes
        wires = old_wires ^ new_wires
        return {
            (self.model.device_names[node], wire.port)
            for row, wire in self.model.affected_wires(nodes, wires)
            for node, peer in ((wire.a, wire.b), (wire.b, wire.a))
            if node not in new_nodes
            and (
                (row in old_wires or peer in old_nodes)
                != (row in new_wires or peer in new_nodes)
                or (node in old_nodes and (row in new_wires or peer in new_nodes))
            )
        }

    def _without_operation(
        self, event: Event, before: nm.EffectiveTimeCase, after: nm.EffectiveTimeCase
    ) -> nm.EffectiveTimeCase:
        identity = cast(dict, event.element)['task']
        previous = tuple(
            (task, phase) for task, phase in before.tasks if task.identity == identity
        )
        other = tuple(
            (task, phase) for task, phase in after.tasks if task.identity != identity
        )
        capacities = dict(after.capacities)
        if event.kind == 'task_end' and 'capacity' in (event.details or {}).get(
            'set', {}
        ):
            for task, _ in previous:
                assert task.target is not None
                row = self.model.time.targets[task.target].row
                earlier = dict(before.capacities)
                if row in earlier:
                    capacities[row] = earlier[row]
                else:
                    capacities.pop(row, None)
        return self.resolver.resolve(
            after.causes,
            tasks=(*other, *previous),
            drains=after.reactions,
            capacities=capacities.items(),
        )

    def _operation_sources(
        self,
        first: int,
        stop: int,
        before: nm.EffectiveTimeCase,
        after: nm.EffectiveTimeCase,
        diff: dict[str, object] | None = None,
    ) -> tuple[dict[object, Cause], dict[object, Cause]]:
        if first == stop:
            return {}, {}
        if diff is None:
            diff = self.model.case_change(before, after)
        if before.capacities == after.capacities and not diff:
            for index in range(first, stop):
                self.events[index] = replace(self.events[index], work_effect='none')
            return {}, {}
        entities = self._operation_entities(before, after)
        carriers = self._operation_carriers(before, after)
        sources: dict[object, list[int]] = defaultdict(list)
        observations: dict[object, list[int]] = defaultdict(list)
        for index in range(first, stop):
            event = self.events[index]
            if stop == first + 1:
                changed, observed = entities, carriers
            elif entities or carriers:
                # A batch applies once. Undo each member against that same
                # final case to find what the individual action changed.
                without = self._without_operation(event, before, after)
                changed = entities & self._operation_entities(without, after)
                observed = carriers & self._operation_carriers(without, after)
            else:
                changed, observed = set(), set()
            self.events[index] = replace(
                event,
                work_effect='carrier' if observed else 'network' if changed else 'none',
            )
            for key in changed:
                sources[key].append(index)
            for key in observed:
                observations[key].append(index)

        def origins(
            keys: set[object], candidates: dict[object, list[int]]
        ) -> dict[object, Cause]:
            return {
                key: Cause(
                    event=options[0] if len(options := candidates[key]) == 1 else None
                )
                for key in keys
            }

        return origins(entities, sources), origins(carriers, observations)

    def _apply_operation(
        self, before: nm.EffectiveTimeCase, diff: dict[str, object], first: int
    ) -> None:
        sources, carriers = self._operation_sources(
            first, len(self.events), before, self.case, diff
        )
        steps = self.sim.steps
        if steps is None:
            self._apply(before, diff)
        else:
            with steps.external(sources, carriers, operation=bool(sources or carriers)):
                self._apply(before, diff)

    def _change_rows(self, instant, subjects, diff) -> None:
        position = self._position(instant)
        for i, (element, kind, cause, details) in enumerate(subjects):
            self.events.append(
                Event(
                    instant,
                    position + i,
                    element,
                    kind,
                    cause,
                    diff,
                    batch=position if i else None,
                    details=details,
                )
            )

    def _position(self, instant: Fraction) -> int:
        return (
            self.events[-1].position + 1
            if self.events and self.events[-1].instant == instant
            else 1
        )

    def _causes(self, entries):
        causes = []
        for kind, fault, interval, source in entries:
            for pick in fault.causes:
                element, name = self.model.cause(pick)
                if interval is not None or kind == 'outage_notice':
                    cause: nm.RecordValue = self.model.cause_record(pick)
                    if interval is not None:
                        cause = {'cause': cause, 'interval': interval}
                elif source == 'process':
                    cause = {'kind': source}
                else:
                    cause = {'kind': source, 'failure': name}
                causes.append((element, kind, name, fault.start, fault.end, cause))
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
        return causes

    def _notices(self, faults: list[nm.TimedFault], instant: Fraction) -> None:
        if self.operations is not None:
            self.operations.announced += tuple(faults)
            self.operations.changed = True
        entries = (('outage_notice', fault, None, None) for fault in faults)
        for element, kind, _, start, end, cause in self._causes(entries):
            details = {'start': start}
            if end < self.changes.horizon:
                details['end'] = end
            self.events.append(
                Event(
                    instant,
                    self._position(instant),
                    element,
                    kind,
                    cause,
                    details=details,
                )
            )

    def _faults(self, batch, instant) -> dict[str, object]:
        entries = []
        for action, index, fault, authored in batch:
            if action == 'start':
                self.active[index] = fault
                self.failed |= fault is self.initial
            elif action == 'end':
                del self.active[index]
            if authored is not None:
                kind = 'outage_start' if action == 'start' else 'outage_end'
                source = None
            else:
                kind = 'failed' if action == 'start' else 'repaired'
                if fault is self.initial:
                    source = 'case'
                elif index < 0:
                    # The campaign's value faults use indices below the queued faults.
                    source = 'value'
                else:
                    source = 'process'
            entries.append((kind, fault, authored, source))
        causes = self._causes(entries)
        before = self.case
        active = tuple(self.active.values())
        if self.operations is None:
            new = self.resolver.resolve(active)
        else:
            self.operations.changed = True
            self.operations.active = active
            new = self.operations.case()
        diff = self._transition(new)
        self._change_rows(
            instant,
            ((element, kind, cause, None) for element, kind, _, _, _, cause in causes),
            diff,
        )
        self._broken_tunnels(instant, before)
        return diff

    def _broken_tunnels(self, instant: Fraction, before: nm.EffectiveTimeCase) -> None:
        if self.tunnels is not None:
            down = (self.model.links_down(case) for case in (before, self.case))
            for tunnel, link in self.tunnels.broken(*down):
                self.events.append(
                    Event(
                        instant,
                        self._position(instant),
                        {'tunnel': self.model.tunnel_record(tunnel)},
                        'tunnel_down',
                        self.model.request.model.links.reference(link),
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

    def _stage(self, action: Action) -> None:
        assert self.operations is not None
        observed = (
            action.kind.startswith('campaign_')
            or (bool(self.competition) and action.kind == 'task_start')
            or action.kind
            in (
                'health_broken',
                'health_restored',
                'task_wait',
                'task_withdrawn',
                'health_wait',
            )
        )
        self.actions.append((action, None if observed else self.operations.case()))

    def _ready_order(self) -> Iterator[tuple[Action, int, frozenset[int]]]:
        """Merge independent decisions by target, preserving each limit's trial order."""
        decisions = [
            (action, *self.competition[nm.task_order(action.identity)])
            for action, _ in self.actions
        ]
        followers: list[list[int]] = [[] for _ in decisions]
        needed: list[int] = []
        previous: dict[int, int] = {}
        order = [_target_order(a.identity, a.kind) for a, _, _ in decisions]
        for i, (_, _, groups) in enumerate(decisions):
            parents = {previous[g] for g in groups if g in previous}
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

    def _batch_starts(self) -> None:
        """Resolve the case of the network once for each batch of independent
        starts.
        """
        assert self.operations is not None
        ordered = list(self._ready_order())
        pending = {key for a, key, _ in ordered if a.kind == 'task_start'}
        self.actions.clear()
        used: set[int] = set()
        for i, (a, k, groups) in enumerate(ordered):
            case = None
            if a.kind == 'task_start':
                pending.remove(k)
                used.update(groups)
                if (
                    i + 1 == len(ordered)
                    or ordered[i + 1][0].kind != 'task_start'
                    or not used.isdisjoint(ordered[i + 1][2])
                ):
                    case = self.operations.case(frozenset(pending))
                    used.clear()
            self.actions.append((a, case))

    def _publish(self, instant: Fraction) -> None:
        """Commit simultaneous ends as one change of the network, and
        independent starts as another.
        """
        if not self.actions:
            return
        before = self.case
        if self.competition:
            # Phase changes precede the queue. Only the latter may be reordered.
            split = next(
                (
                    i
                    for i, (a, _) in enumerate(self.actions)
                    if a.kind in ('task_start', 'task_wait')
                ),
                len(self.actions),
            )
            if split < len(self.actions):
                prefix, self.actions = self.actions[:split], self.actions[split:]
                self._batch_starts()
                self.actions[:0] = prefix
        i = 0
        while i < len(self.actions):
            action, case = self.actions[i]
            stop = i + 1
            if action.kind == 'task_end' or (
                action.kind == 'task_start' and case is None
            ):
                while (
                    stop < len(self.actions)
                    and self.actions[stop][0].kind == action.kind
                ):
                    stop += 1
                    if (
                        action.kind == 'task_start'
                        and self.actions[stop - 1][1] is not None
                    ):
                        break
                last = self.actions[stop - 1][1]
                assert last is not None
                rows = sorted(
                    (a for a, _ in self.actions[i:stop]),
                    key=lambda a: _target_order(a.identity, a.kind),
                )
                prior, first = self.case, len(self.events)
                diff = self._transition(last)
                self._change_rows(
                    instant,
                    (
                        ({'task': a.identity}, a.kind, a.identity[0], a.details)
                        for a in rows
                    ),
                    diff,
                )
                if action.kind != 'task_end':
                    self._apply_operation(prior, diff, first)
                i = stop
                continue
            if action.kind.startswith('campaign_'):
                details = action.details
                if details and 'targets' in details:
                    targets = self.model.time.targets
                    names = tuple(
                        (targets[i].kind, targets[i].name) for i in details['targets']
                    )
                    details = {**details, 'targets': names}
                self.events.append(
                    Event(
                        instant,
                        self._position(instant),
                        {'campaign': action.identity[0]},
                        action.kind,
                        None,
                        details=details,
                    )
                )
                i = stop
                continue
            prior, first = self.case, len(self.events)
            changes = self._transition(case) if case is not None else None
            key = 'group' if action.kind.startswith('health_') else 'task'
            self.events.append(
                Event(
                    instant,
                    self._position(instant),
                    {key: action.identity},
                    action.kind,
                    action.identity[0],
                    changes,
                    reason=action.reason,
                    phase=action.phase,
                    breaches=action.breaches,
                    details=action.details,
                )
            )
            if changes is not None:
                self._apply_operation(prior, changes, first)
            i = stop
        self.actions.clear()
        self._broken_tunnels(instant, before)

    def _finish(self, instant: Fraction, batch: Batch[nm.TimedFault]) -> None:
        ops = self.operations
        assert ops is not None
        ops.finish(instant)
        self._publish(instant)
        if self.faults is not None:
            # Static intervals have positive IDs. Keep a separate key per
            # bound value fault, even when two have identical causes.
            ended, starts, wake = self.faults.advance(instant, ops.values)
            for i in ended:
                key = -1 - i
                ops.matches.pop(id(self.active[key]))
                batch.faults.append(('end', key, self.active[key], None))
            for i, interval in starts.items():
                source = self.faults.faults[i]
                fault = source.at(*interval)
                ops.matches[id(fault)] = source
                batch.faults.append(('start', -1 - i, fault, None))
            self.changes.work('faults', wake)

    def _fault_sources(
        self, start: int, before: nm.EffectiveTimeCase, *, carrier_only: bool = False
    ) -> dict[object, Cause]:
        """Bind changes of router and port inputs to the faults that caused them."""
        touched = (
            self._operation_carriers(before, self.case)
            if carrier_only
            else self._operation_entities(before, self.case)
        )
        if not touched:
            return {}
        reference = self.model.request.model.links.reference
        old, new = before.failures, self.case.failures
        direct: dict[tuple[str, tuple], bool] = {}
        for (
            effect,
            prior_nodes,
            next_nodes,
            prior_links,
            next_links,
            prior_edges,
            next_edges,
        ) in (
            ('down', old.nodes, new.nodes, old.links, new.links, old.edges, new.edges),
            (
                'drop',
                old.drop_nodes,
                new.drop_nodes,
                old.drop_links,
                new.drop_links,
                old.drop_edges,
                new.drop_edges,
            ),
        ):
            nodes, links, edges = set(next_nodes), set(next_links), set(next_edges)
            for row in set(prior_nodes) ^ nodes:
                direct[effect, (('node', self.model.nodes[row]),)] = row in nodes
            for row in set(prior_links) ^ links:
                direct[effect, tuple(sorted(reference(row).items()))] = row in links
            for row, sender in set(prior_edges) ^ edges:
                direct[effect, tuple(sorted(reference(row, sender).items()))] = (
                    row,
                    sender,
                ) in edges
        reported = set()
        by_element: dict[tuple[tuple[str, str | tuple[str, str]], ...], list[int]] = {}
        wire_effects: dict[int, set[int]] = defaultdict(set)
        whole_wires: dict[int, set[int]] = defaultdict(set)
        node_effects: dict[int, set[int]] = defaultdict(set)
        losses, repairs = set(), set()
        for index, event in enumerate(self.events[start:], start):
            if event.kind in ('failed', 'repaired', 'outage_start', 'outage_end'):
                element = cast(dict[str, str | tuple[str, str]], event.element)
                authored = event.kind in ('outage_start', 'outage_end')
                cause = (
                    cast(dict, cast(dict, event.cause)['cause'])
                    if authored
                    else {
                        'element': element,
                        'effect': 'down',
                        'failure': cast(dict, event.cause).get(
                            'failure', element.get('physical')
                        ),
                    }
                )
                key = tuple(sorted(element.items()))
                starting = event.kind in ('failed', 'outage_start')
                if authored and ('node' in element or 'link' in element):
                    transition = cause['effect'], key
                    if direct.get(transition) != starting or transition in reported:
                        continue
                    # Several rows covering one transition share its first event.
                    reported.add(transition)
                if not carrier_only or cause['effect'] == 'down':
                    by_element.setdefault(key, []).append(index)
                if cause['effect'] != 'down':
                    continue
                if starting:
                    losses.add(index)
                else:
                    repairs.add(index)
                if 'physical' in element:
                    if self._fault_effects is None:
                        self._fault_effects = nm.FailureEffects(
                            self.model.request.model
                        )
                    choice = self._fault_effects.resolve(cause)
                    if choice is not None:
                        for row, forward, reverse in choice.action.wire_rows:
                            wire_effects[row].add(index)
                            if forward == reverse == 1:
                                whole_wires[row].add(index)
                        for node in choice.action.node_rows:
                            node_effects[node].add(index)
        sources: dict[object, Cause] = {}
        down_nodes, down_wires = (
            set(self.case.failures.nodes),
            set(self.case.failures.links),
        )
        new_nodes = down_nodes.difference(before.failures.nodes)
        new_wires = down_wires.difference(before.failures.links)
        returning = set(before.failures.nodes) - down_nodes
        node_events: dict[int, set[int]] = {}
        for node in self.model.router_rows:
            events = by_element.get((('node', self.model.nodes[node]),), ())
            candidates = node_events[node] = set(events) or node_effects.get(
                node, set()
            )
            name = self.model.device_names[node]
            if candidates and name in touched:
                sources[name] = Cause(
                    event=next(iter(candidates)) if len(candidates) == 1 else None
                )
        for row, wire in self.model.wires.items():
            events = by_element.get(tuple(sorted(reference(row).items())), ())
            wire_events = set(events).union(
                *(
                    by_element.get(tuple(sorted(reference(row, end).items())), ())
                    for end in (wire.a, wire.b)
                )
            )
            physical = wire_effects.get(row, set())
            cut = (wire_events | whole_wires.get(row, set())) & losses
            for node, peer in ((wire.a, wire.b), (wire.b, wire.a)):
                key = self.model.device_names[node], wire.port
                if key not in touched:
                    continue
                own_events, peer_events = node_events[node], node_events[peer]
                candidates = wire_events | physical | peer_events | own_events
                # The carrier samples the physical wire before the peer's
                # enabled state. A returning router can only start sampling now.
                if node in returning and (row in down_wires or peer in down_nodes):
                    observed = own_events & repairs
                elif row in new_wires and cut:
                    observed = cut
                elif peer in new_nodes:
                    observed = peer_events & losses
                elif node in new_nodes:
                    observed = own_events & losses
                elif row in new_wires:
                    observed = physical & losses
                elif candidates:
                    observed = candidates
                else:
                    continue
                sources[key] = Cause(
                    event=next(iter(observed)) if len(observed) == 1 else None
                )
        return sources

    def _advance(self, instant: Fraction) -> None:
        ops = self.operations
        before = self.case
        first_end = len(self.events)
        batch = self.changes.take(instant, self._finish if ops is not None else None)
        steps = self.sim.steps
        stops = first_end
        while stops < len(self.events) and self.events[stops].kind == 'task_end':
            stops += 1
        end_sources, end_carriers = self._operation_sources(
            first_end, stops, before, self.case
        )
        after_ends = self.case
        flows = None
        if batch.offers is not None:
            current = self.model.split_amounts(batch.offers.amounts(instant))
            if current != self._flows:
                flows = self._flows = current
        finished = before is not self.case
        if batch.notices:
            self._notices(batch.notices, instant)
        first_fault = len(self.events)
        diff = self._faults(batch.faults, instant) if batch.faults else {}
        # Keep individual observations but commit the final inputs together.
        if finished:
            diff = self.model.case_change(before, self.case)
        if steps is not None and (batch.faults or end_sources or end_carriers):
            sources = (
                self._fault_sources(first_fault, after_ends) if batch.faults else {}
            )
            for key, cause in end_sources.items():
                sources[key] = Cause() if key in sources else cause
            carriers = None
            if ops is not None:
                carriers = end_carriers
                if batch.faults:
                    changed = self._operation_carriers(after_ends, self.case)
                    fault_carriers = self._fault_sources(
                        first_fault, after_ends, carrier_only=True
                    )
                    carriers.update(
                        {key: fault_carriers.get(key, Cause()) for key in changed}
                    )
            with steps.external(
                sources, carriers, operation=bool(end_sources or end_carriers)
            ):
                self._apply(before, diff, flows)
        else:
            self._apply(before, diff, flows)
        if batch.offers is not None:
            for address in batch.offers.changed_at(instant):
                self.events.append(
                    Event(
                        instant,
                        self._position(instant),
                        {'demand': address},
                        'demand_change',
                        None,
                    )
                )
            self.changes.offers(batch.offers, instant)
        if ops is None or not batch.wakes_work:
            return
        try:
            wake = ops.advance(instant, tuple(self.active.values()))
        except Contention as conflict:
            raise Disputed(
                dict(kind='order', instant=instant, members=ops.members(conflict))
            ) from None
        self._publish(instant)
        self.changes.work('operations', wake)

    def visible_events(self, end: Fraction) -> tuple[Event, ...]:
        """Events inside coverage, then a report at its end for each task not done."""
        rows = [event for event in self.events if event.instant < end]
        if self.operations is not None:
            terminal = [
                (task.identity, status)
                for task, status, _ in self.operations.outcomes(end)
                if status != 'complete'
            ]
            terminal.sort(key=lambda item: _target_order(*item))
            rows.extend(
                Event(end, position, {'task': identity}, kind, identity[0])
                for position, (identity, kind) in enumerate(terminal, 1)
            )
        return tuple(rows)


class Disputed(RuntimeError):
    def __init__(self, reason: dict[str, nm.RecordValue]):
        self.reason = reason


def _target_order(identity: tuple, kind: str) -> tuple:
    plan, *target = nm.task_order(identity)
    return (*target, kind, plan)


def next_hop(
    model: ModelNetwork, node: int, link: str, weight: object
) -> dict[str, object]:
    """The recorded form of a router's next hop over one wire."""
    wire = model.wire_ids[link]
    record: dict[str, object] = {'link': wire.name, 'weight': weight}
    if wire.expanded:
        peer = wire.b if wire.a == node else wire.a
        record.update({'from': model.nodes[node], 'to': model.nodes[peer]})
    return record


def capture_record(
    model: ModelNetwork,
    sim: Simulation,
    case: nm.EffectiveTimeCase,
    instant: SimTime,
    digest: str,
) -> tuple[dict[str, object] | None, str | None]:
    """Return the recorded table installed at *instant*, or why there is none."""

    links = model.request.model.links

    def direction(row: int, sender: object) -> dict[str, object]:
        a, b = (links.column(end).value_at(row) for end in ('end_a', 'end_b'))
        peer = b if sender == a else a
        return {'links': links.addresses[row], 'from': sender, 'to': peer}

    capture = sim.timeline.forwarding_at(instant)
    if capture.snapshot is None:
        return None, capture.reason
    state = capture.snapshot
    if model.domain is None or not model.flows:
        return None, 'no_forwarding'
    # Replay reads capacity from the original model. The table format
    # cannot describe a replacement nominal or installed tunnels.
    if case.capacities or model.meshes:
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
                    native = state.links[interface.link]
                    if (
                        device.config.local_repair
                        and not native.oper.state
                        and interface.oper.carrier_effective
                    ):
                        return None, 'local_detection_pending'
                    hops.append(next_hop(model, node, interface.link, weight))
                row['next_hops'] = hops
            rows.append(row)
    offers = [
        {
            'demand': flow.demand,
            'expansion': flow.expansion,
            'sources': [
                {
                    'node': model.nodes[flow.source],
                    'units': int(state.demands[flow.id].rate),
                }
            ],
        }
        for flow in model.flows
    ]
    failed = case.failures
    down: list[object] = [{'nodes': model.nodes[row]} for row in failed.nodes]
    if any('ends' in links.reference(row) for row in failed.links):
        return None, 'expanded_wire_capture_condition'
    down.extend({'links': links.addresses[row]} for row in failed.links)
    if failed.edges or failed.circuits:
        return None, 'unsupported_capture_action'
    soft = case.drains.soft
    recording_case: dict[str, object] = {}
    if down:
        recording_case['down'] = down
    drains: list[object] = [{'nodes': model.nodes[row]} for row in soft.nodes]
    for wire_row in soft.links:
        if ends := links.reference(wire_row).get('ends'):
            # A whole expanded wire is named by its two directed selections.
            drains.extend(direction(wire_row, end) for end in ends)
        else:
            drains.append({'links': links.addresses[wire_row]})
    drains.extend(direction(row, model.nodes[sender]) for row, sender in soft.edges)
    if drains:
        recording_case['drain'] = {'soft': drains}
    at = model.offset(instant)
    record = {
        'model': {
            'digest': digest,
            'producer': 'netlab-sim',
            'captured_at': at.numerator
            if at.denominator == 1
            else nm.fraction_text(at),
        },
        'offers': {'q': str(model.q), 'rows': offers},
        'forwarding': rows,
        **({'case': recording_case} if recording_case else {}),
    }
    return record, None
