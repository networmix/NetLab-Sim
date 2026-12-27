"""How a run's forwarding changed, and the steps that led to every change."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from fractions import Fraction
from itertools import chain
from typing import TYPE_CHECKING, cast

import netlab_model as nm  # pyright: ignore[reportMissingImports]

from netlab_sim._adapter import Event as ModelEvent
from netlab_sim._adapter import ModelNetwork, next_hop
from netlab_sim._base.core import SimTime
from netlab_sim._model import derive
from netlab_sim._model import forwarding as fw
from netlab_sim._model.addressing import AddressFamily
from netlab_sim._model.interfaces import l3_usable
from netlab_sim._model.network import _View
from netlab_sim._model.srv6 import PolicyByClass
from netlab_sim._runtime import Simulation
from netlab_sim._runtime.steps import (
    CONTROLLER,
    CONTROLLER_READ,
    DATAGRAM,
    MESSAGE,
    SESSION,
    Cause,
    Step,
)
from netlab_sim._runtime.timeline import (
    Event,
    FibEvent,
    InterfaceOperEvent,
    LagEvent,
    Record,
)

if TYPE_CHECKING:
    from netlab_sim._tunnels import TunnelControl

_WAITS = {
    CONTROLLER_READ: 'controller_read',
    CONTROLLER: 'controller',
    derive.CARRIER: 'detection',
    derive.LAG: 'member_up',
    derive.IGP: 'spf',
    derive.FIB: 'fib_update',
}
_AGENT_WAITS = {'bgp': 'bgp_decision'}
_MESSAGES = {'bgp': 'bgp_update'}
_TIMERS = {
    'spf': 'spf',
    'delete': 'route_delete',
    'down': 'link_down',
    'adj': 'adjacency',
    'hello': 'discovery',
    'hold': 'hold',
    'beat': 'heartbeat',
    DATAGRAM: 'hello',
    SESSION: 'session',
}
# These timers run while nothing happens, so what armed them led to nothing.
_IDLE = ('hold', 'heartbeat')

# What installs a route, by the name of its client. The record names no others.
_PROTOCOLS = ('igp', 'open_r', 'bgp')

_Hops = tuple[tuple[str, int], ...]
_Tunnels = tuple[nm.Tunnel, ...]
_Route = tuple[str | None, _Hops, _Tunnels, bool]
_NONE: _Route = (None, (), (), False)
_Target = tuple[int, int]
"""A mesh, 0 for traffic outside them, and a destination."""


class Recovery:
    """Watch one settled simulation from now on."""

    def __init__(
        self, model: ModelNetwork, sim: Simulation, tunnels: TunnelControl | None
    ) -> None:
        self.model, self.sim, self.tunnels = model, sim, tunnels
        self.steps = sim.watch_steps()
        neighbors = {node: set() for node in model.router_rows}
        for wire in model.wires.values():
            neighbors[wire.a].add(wire.b)
            neighbors[wire.b].add(wire.a)
        for node in model.router_rows:
            name = model.device_names[node]
            if name in self.steps.components:
                continue
            pending = [node]
            while pending:
                current = pending.pop()
                device = model.device_names[current]
                if device not in self.steps.components:
                    self.steps.components[device] = node
                    pending.extend(neighbors[current])
        self.destinations = {flow.destination for flow in model.flows if not flow.mesh}
        self.targets = tuple((0, node) for node in sorted(self.destinations))
        # Only the ends of a mesh look up its traffic. Between them it is in a tunnel.
        self.meshed: dict[int, list[_Target]] = {}
        for mesh in sorted({flow.mesh for flow in model.flows if flow.mesh}):
            flows = [flow for flow in model.flows if flow.mesh == mesh]
            ends = {node for flow in flows for node in (flow.source, flow.destination)}
            ends |= {
                node
                for pair in model.tunnel_pairs
                if pair[0] == mesh
                for node in pair[1:]
            }
            for node in ends:
                self.meshed.setdefault(node, []).extend(
                    (mesh, target)
                    for target in sorted({node, *(f.destination for f in flows)})
                )
        self._nodes = {model.nodes[node]: node for node in model.router_rows}
        self._event_count = 0
        self.woken: dict[int, Cause | None] = {}
        """The routers with an event at this instant, and the step it came with."""
        self.tables: dict[tuple[int, _Target], _Route] = {}
        self.changes: list[
            tuple[SimTime, int, Cause | None, list[tuple[_Target, _Route]]]
        ] = []
        self.initial = [
            (
                node,
                self._read(
                    node, chain(self._plain_targets(node), self.meshed.get(node, ()))
                ),
            )
            for node in model.router_rows
        ]
        sim.timeline.on_record.append(self._record)

    def _plain_targets(self, node: int) -> Iterator[_Target]:
        yield from self.targets
        if node not in self.destinations:
            yield 0, node

    def _read(
        self, node: int, targets: Iterable[_Target]
    ) -> list[tuple[_Target, _Route]]:
        """Update a router's routes and return those that changed."""
        state, name = self.sim.state, self.model.device_names[node]
        device = state.devices[name]
        fib = device.fibs.get(AddressFamily.IPV4)
        changed = []
        for target in targets:
            mesh, destination = target
            decapsulates = False
            if mesh and destination == node:
                outer = device.fibs.get(AddressFamily.IPV6)
                terminal = (
                    None if outer is None else outer.lookup(self.model.terminals[node])
                )
                decapsulates = terminal is not None and terminal.action == fw.SRV6_LOCAL
            route = (None, (), (), True) if decapsulates else _NONE
            address = self.model.address(destination, mesh)
            entry = None if fib is None else fib.lookup(address)
            if entry is not None and entry.action == fw.RECEIVE:
                route = 'local', (), (), decapsulates
            elif (
                fib is not None
                and entry is not None
                and entry.action == fw.FORWARD
                and (group := fib.group(entry)) is not None
            ):
                legs, weights = fw.live_legs(
                    _View(state, name), group, AddressFamily.IPV4
                )
                source = entry.contributing[0][2].name
                protocol = source if source in _PROTOCOLS else None
                if any(leg.encap is not None for leg in group.adjacencies):
                    if tunnels := self._tunnels(node, mesh, group):
                        route = protocol, (), tunnels, decapsulates
                elif legs:
                    hops = tuple(
                        (device.interfaces[leg.interface].link, weight)
                        for leg, weight in zip(legs, weights, strict=True)
                    )
                    route = protocol, hops, (), decapsulates
            if self.tables.get((node, target)) != route:
                self.tables[node, target] = route
                changed.append((target, route))
        return changed

    def _tunnels(self, node: int, mesh: int, group: fw.NexthopGroup) -> _Tunnels:
        """The installed LSP groups usable for the selected policy tails."""
        assert self.tunnels is not None
        device = self.sim.state.devices[self.model.device_names[node]]
        ends = set()
        for leg in group.adjacencies:
            assert isinstance(leg.encap, PolicyByClass)
            ends.add(self.model.tail(leg.encap.endpoint))
        found = []
        for tail in sorted(ends):
            tunnels = [
                tunnel
                for tunnel in self.tunnels.installed.get(node, ())
                if tunnel.tail == tail and tunnel.mesh == self.model.meshes[mesh - 1]
            ]
            if device.config.local_repair:
                tunnels = [
                    tunnel
                    for tunnel in tunnels
                    if l3_usable(
                        device.interfaces[self.model.wires[tunnel.links[0]].port],
                        AddressFamily.IPV6,
                    )
                ] or tunnels
            found.extend(tunnels)
        return tuple(found)

    def _record(self, record: Record, events: Iterable[Event]) -> None:
        nodes = {
            self.model.node_rows[event.device]
            for event in events
            if isinstance(event, (FibEvent, InterfaceOperEvent, LagEvent))
        }
        for node in sorted(nodes):
            step = self.steps.here(self.model.device_names[node])
            if node in self.meshed:
                self.woken[node] = step
            if changed := self._read(node, self._plain_targets(node)):
                self.changes.append((record.time, node, step, changed))

    def settled(self, events: list[ModelEvent]) -> None:
        """Look at mesh tables after any installations at this instant."""
        if self.tunnels is None:
            return
        replaced = {}
        for index in range(self._event_count, len(events)):
            installed = events[index].installed
            if installed:
                for key in ('removed', 'added'):
                    for tunnel in cast(tuple[dict[str, str], ...], installed[key]):
                        node = self._nodes[tunnel['head']]
                        replaced[node] = Cause(event=index)
        self._event_count = len(events)
        woken, self.woken = self.woken, {}
        for node in sorted((replaced.keys() | woken.keys()) & self.meshed.keys()):
            by_cause: dict[Cause | None, list[tuple[_Target, _Route]]] = {}
            for target, route in self._read(node, self.meshed[node]):
                cause = woken.get(node)
                if target[1] != node:
                    cause = replaced.get(node, cause)
                by_cause.setdefault(cause, []).append((target, route))
            for cause, changed in by_cause.items():
                self.changes.append((self.sim.env.now, node, cause, changed))

    # -- the recorded row -------------------------------------------------------

    def row(self, covered: Fraction) -> dict[str, nm.RecordValue]:
        """The changes within coverage and the steps behind them, causes first."""
        told = _Told(self.model, self.sim, self.steps.rows)
        # Multiple rounds at an instant can edit the same route. Only the
        # final value at that instant was observable to delivery.
        final = {}
        for time, node, cause, routes in self.changes:
            for target, route in routes:
                final[time, node, target] = cause, route
        groups: dict[
            tuple[SimTime, int, Cause | None], list[tuple[_Target, _Route]]
        ] = {}
        for (time, node, target), (cause, route) in final.items():
            groups.setdefault((time, node, cause), []).append((target, route))
        changes = []
        for (time, node, cause), routes in groups.items():
            instant = self.model.offset(time)
            if instant >= covered:
                break
            change: dict[str, object] = {
                'instant': _number(instant),
                'node': self.model.nodes[node],
                'routes': self._routes(node, routes),
                **_event(None if cause is None else cause.event),
            }
            if (
                cause is not None
                and cause.step is not None
                and (step := told.last(cause.step)) is not None
                and told.rows[step]['end'] == instant
            ):
                change['step'] = step
            changes.append(change)
        return cast(
            dict[str, nm.RecordValue],
            {
                'initial': tuple(
                    {
                        'node': self.model.nodes[node],
                        'routes': self._routes(node, routes),
                    }
                    for node, routes in self.initial
                    if routes
                ),
                'changes': tuple(changes),
                'steps': tuple(told.rows),
            },
        )

    def _routes(self, node: int, routes: list[tuple[_Target, _Route]]) -> object:
        return tuple(
            {
                'destination': self.model.nodes[target],
                **({'mesh': self.model.mesh_name(mesh)} if mesh else {}),
                **({} if protocol is None else {'protocol': protocol}),
                **({'decapsulates': True} if decapsulates else {}),
                'next_hops': tuple(
                    next_hop(self.model, node, link, weight) for link, weight in hops
                ),
                **(
                    {'tunnels': tuple(map(self.model.tunnel_record, tunnels))}
                    if tunnels
                    else {}
                ),
            }
            for (mesh, target), (protocol, hops, tunnels, decapsulates) in routes
        )


def _event(event: int | None) -> dict[str, object]:
    return {'cause': 'unknown'} if event is None else {'event': event}


class _Told:
    """Recorded steps: each wait and each message that took time, with its cause."""

    def __init__(self, model: ModelNetwork, sim: Simulation, steps: list[Step]) -> None:
        self.model, self.sim, self.steps = model, sim, steps
        self.rows: list[dict[str, object]] = []
        self._last: dict[int, int | None] = {}

    def last(self, step: int) -> int | None:
        """The row that ends with this step, None if nothing before it took time."""
        wanted, seen = [step], set()
        while wanted:
            at = wanted.pop()
            if at not in self._last and at not in seen:
                seen.add(at)
                wanted.extend(self._before(at))
        for at in sorted(seen):  # A step is recorded after everything it follows.
            self._tell(at)
        return self._last[step]

    def _before(self, at: int) -> Iterator[int]:
        step = self.steps[at]
        for cause in (step.cause, *(cause for _, cause in step.joined)):
            if (
                cause is not None
                and cause.step is not None
                and _timer(cause) not in _IDLE
            ):
                yield cause.step

    def _tell(self, at: int) -> None:
        step = self.steps[at]
        last = None if step.cause is None else self._carry(step, step.since, step.cause)
        kind = _WAITS.get(step.kind) or _AGENT_WAITS.get(_agent(step))
        if kind is not None and (step.time > step.since or step.kind == derive.FIB):
            node = _device(step)
            joined = dict.fromkeys(
                self._carry(step, time, cause) for time, cause in step.joined
            )
            others = tuple(row for row in joined if row not in (None, last))
            event = None if step.cause is None else step.cause.event
            last = self._add(kind, node, node, step.since, step.time, last, event)
            if step.kind == derive.CARRIER:
                device, port = step.entity
                wire = self.model.ports[port]
                self.rows[last]['link'] = wire.name
                if wire.expanded:
                    self.rows[last]['to'] = self.model.nodes[
                        self.model.far_end(wire.row, self.model.node_rows[device])
                    ]
            joined = tuple(
                row
                for row in others
                if self.rows[row]['end'] >= self.rows[last]['start']
            )
            if joined:
                self.rows[last]['joined'] = joined
        self._last[at] = last

    def _carry(self, step: Step, time: SimTime, cause: Cause) -> int | None:
        """The row with which a cause reached this step, by a timer or a message."""
        if cause.step is None:
            return None
        sent, kind = self.steps[cause.step], _timer(cause)
        last = None if kind in _IDLE else self._last[cause.step]
        if time <= sent.time:
            return last
        if cause.via == MESSAGE:
            kind = _MESSAGES.get(_agent(sent), 'flooding')
        node = _device(step)
        sender = _device(sent) if cause.via in (MESSAGE, DATAGRAM) else node
        return self._add(kind, sender, node, sent.time, time, last, cause.event)

    def _add(
        self,
        kind: str,
        node: str | None,
        to: str | None,
        start: SimTime,
        end: SimTime,
        after: int | None,
        event: int | None,
    ) -> int:
        names, rows = self.model.nodes, self.model.node_rows
        row: dict[str, object] = {
            'kind': kind,
            **({} if node is None else {'node': names[rows[node]]}),
            'start': _number(self.model.offset(start)),
            'end': _number(self.model.offset(end)),
            **_event(event),
        }
        if to is not None and to != node:
            row['to'] = names[rows[to]]
        if after is not None and self.rows[after]['end'] == row['start']:
            row['after'] = after
        self.rows.append(row)
        return len(self.rows) - 1


def _device(step: Step) -> str | None:
    """The router of a step, None for the controller."""
    return step.entity[0] if isinstance(step.entity, tuple) else step.entity


def _agent(step: Step) -> str:
    return step.entity[1] if step.kind == derive.AGENT else ''


def _timer(cause: Cause) -> str:
    return _TIMERS.get((cause.via or '').partition(':')[0], 'timer')


def _number(value: Fraction) -> int | Fraction:
    return value.numerator if value.denominator == 1 else value


__all__ = ['Recovery']
