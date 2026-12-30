"""How a run's forwarding changed, and the steps that led to every change."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from fractions import Fraction
from itertools import chain
from typing import TYPE_CHECKING, cast

import netlab_model as nm  # pyright: ignore[reportMissingImports]

from netlab_sim._adapter import ModelNetwork, next_hop
from netlab_sim._base.core import SimTime
from netlab_sim._model import derive
from netlab_sim._model import forwarding as fw
from netlab_sim._model.addressing import AddressFamily
from netlab_sim._model.network import _View
from netlab_sim._model.srv6 import (
    END_B6_ENCAPS_RED,
    END_X,
    PolicyByClass,
    PolicyProgram,
    TunnelContinuations,
)
from netlab_sim._runtime import Simulation
from netlab_sim._runtime.steps import (
    CONTROLLER,
    CONTROLLER_READ,
    DATAGRAM,
    MESSAGE,
    SESSION,
    Cause,
    Step,
    Steps,
)
from netlab_sim._runtime.timeline import (
    Event,
    FibEvent,
    InterfaceOperEvent,
    LagEvent,
    Record,
)
from netlab_sim._tunnels import ControllerAnswer
from netlab_sim.bgp import route_order

if TYPE_CHECKING:
    from netlab_sim._model.state import StateDelta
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
_Tunnels = tuple[tuple[nm.Tunnel, Fraction, TunnelContinuations], ...]


@dataclass(frozen=True, slots=True)
class _Route:
    protocol: str | None = None
    hops: _Hops = ()
    tunnels: _Tunnels = ()
    decapsulates: bool = False
    no_route: Fraction = Fraction(0)
    tunnel_egress: tuple[int, ...] = ()
    tunnel_continuations: tuple[int, ...] = ()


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
        # Only the ends of a mesh and the borders of an AS look up its traffic. Between
        # them it is in a tunnel.
        self.meshed: dict[int, list[_Target]] = {}
        for mesh in sorted({flow.mesh for flow in model.flows if flow.mesh}):
            flows = [flow for flow in model.flows if flow.mesh == mesh]
            ends = {node for flow in flows for node in (flow.source, flow.destination)}
            for node in ends | model.borders:
                self.meshed.setdefault(node, []).extend(
                    (mesh, target)
                    for target in sorted({node, *(f.destination for f in flows)})
                )
        self._adjacency_sids: dict[int, tuple[tuple[int, int], ...]] = {}
        if tunnels is not None:
            tunnels.watch_installations()
            for node in model.router_rows:
                device = sim.state.devices[model.device_names[node]]
                if device.srv6_sids:
                    self._adjacency_sids[node] = tuple(
                        (sid.sid, model.ports[sid.interface].row)
                        for sid in device.srv6_sids.sids.values()
                        if sid.persistent and sid.interface in model.ports
                    )
        self.policy_answers: dict[int, dict[tuple[int, int], ControllerAnswer]] = {}
        self.woken: dict[int, Cause | None] = {}
        """The routers with an event at this instant, and the step it came with."""
        self.tables: dict[tuple[int, _Target], _Route] = {}
        self.changes: list[
            tuple[
                SimTime,
                int,
                Cause | ControllerAnswer | None,
                list[tuple[_Target, _Route]],
            ]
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
        if tunnels is not None:
            sim.network.on_delta.append(self._policies_changed)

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
            route = _Route(decapsulates=decapsulates)
            address = self.model.address(destination, mesh)
            entry = None if fib is None else fib.lookup(address)
            if entry is not None and entry.action == fw.RECEIVE:
                route = _Route('local', decapsulates=decapsulates)
            elif (
                fib is not None
                and entry is not None
                and entry.action == fw.FORWARD
                and (group := fib.group(entry)) is not None
            ):
                view = _View(state, name)
                source = entry.contributing[0][2].name
                protocol = source if source in _PROTOCOLS else None
                if any(leg.encap is not None for leg in group.adjacencies):
                    tunnels, missing = self._tunnels(view, node, mesh, group)
                    route = _Route(
                        protocol,
                        tunnels=tunnels,
                        decapsulates=decapsulates,
                        no_route=missing,
                    )
                else:
                    legs, weights = fw.live_legs(view, group, AddressFamily.IPV4)
                    if legs:
                        hops = tuple(
                            (device.interfaces[leg.interface].link, weight)
                            for leg, weight in zip(legs, weights, strict=True)
                        )
                        route = _Route(protocol, hops, decapsulates=decapsulates)
            if not mesh and destination == node and self.tunnels is not None:
                outer = device.fibs.get(AddressFamily.IPV6)
                if outer is not None:
                    route = replace(
                        route,
                        tunnel_egress=tuple(
                            sorted(
                                link
                                for address, link in self._adjacency_sids.get(node, ())
                                if (sid := outer.lookup(address)) is not None
                                and sid.action == fw.SRV6_LOCAL
                                and sid.sid.behavior == END_X
                            )
                        ),
                        tunnel_continuations=self._continuations(outer),
                    )
            if self.tables.get((node, target)) != route:
                self.tables[node, target] = route
                changed.append((target, route))
        return changed

    @staticmethod
    def _continuations(fib: fw.Fib) -> tuple[int, ...]:
        """Which local binding SIDs can invoke their installed segment lists."""
        return tuple(
            sorted(
                key[0]
                for key, program in fib.policy_programs.items()
                if program.continuation_sid is not None
                and (entry := fib.lookup(program.continuation_sid)) is not None
                and entry.action == fw.SRV6_LOCAL
                and entry.sid.behavior == END_B6_ENCAPS_RED
                and entry.sid.policy == key
                and fw.binding_lists(fib, entry.sid)
            )
        )

    def _tunnels(
        self, view: _View, node: int, mesh: int, group: fw.NexthopGroup
    ) -> tuple[_Tunnels, Fraction]:
        """Read the installed lists of each policy selected by this mesh."""
        fib = view.fib(AddressFamily.IPV6)
        policies: Counter[tuple[int, int]] = Counter()
        missing = Fraction(0)
        for leg in group.adjacencies:
            assert isinstance(leg.encap, PolicyByClass)
            ref = leg.encap.policy(mesh)
            if ref is None:
                missing += leg.weight
            else:
                policies[ref.endpoint, ref.color] += leg.weight
        found = []
        for (endpoint, color), share in sorted(policies.items()):
            if not share:
                continue
            program: PolicyProgram | None = (
                fib.policy_programs.get((color, endpoint)) if fib is not None else None
            )
            if not program or not program.tunnels:
                missing += share
                continue
            live = (
                fw.live_policy_starts(view, program.lists)
                if len(program.lists) > 1 and view.local_repair()
                else set()
            )
            lsps: dict[tuple[tuple[int, ...], TunnelContinuations], list[int]] = (
                defaultdict(list)
            )
            weights: Counter[tuple[tuple[int, ...], TunnelContinuations]] = Counter()
            for (encap, weight), path in zip(
                program.lists, program.tunnels, strict=True
            ):
                if path is not None and (not live or encap.entries[0] in live):
                    number, links, continuations = path
                    lsps[links, continuations].append(number)
                    weights[links, continuations] += weight
            total = weights.total()
            if not total:
                missing += share
                continue
            tail, name = self.model.tail(endpoint), self.model.meshes[mesh - 1]
            for links, continuations in sorted(
                lsps,
                key=lambda path: (
                    route_order(node, path[0], self.model.far_end),
                    path[1],
                ),
            ):
                tunnel = nm.Tunnel(
                    name, node, tail, links, tuple(lsps[links, continuations])
                )
                weight = Fraction(share * weights[links, continuations], total)
                found.append((tunnel, weight, continuations))
        return tuple(found), missing

    def _record(self, record: Record, events: Iterable[Event]) -> None:
        nodes = {
            self.model.node_rows[event.device]
            for event in events
            if isinstance(event, (FibEvent, InterfaceOperEvent, LagEvent))
        }
        for node in sorted(nodes):
            self._update(record.time, node)

    def _policies_changed(
        self, time: SimTime, _origin: object, delta: StateDelta
    ) -> None:
        """An installed policy can change while all FIB prefixes stay the same."""
        assert self.tunnels is not None
        for name in delta.devices().changed:
            old = delta.old.devices[name].fibs.get(AddressFamily.IPV6)
            new = delta.new.devices[name].fibs.get(AddressFamily.IPV6)
            if old is new:
                continue
            before = old.policy_programs if old is not None else {}
            after = new.policy_programs if new is not None else {}
            if before != after:
                node = self.model.node_rows[name]
                if node in self.meshed:
                    answers = self.policy_answers.setdefault(node, {})
                    for key in before.keys() | after.keys():
                        program = after.get(key)
                        if before.get(key) != program:
                            answer = self.tunnels.installed_answer(node, key, program)
                            if answer is None:
                                answers.pop(key, None)
                            else:
                                answers[key] = answer
                self._update(time, node)

    def _update(self, time: SimTime, node: int) -> None:
        step = self.steps.here(self.model.device_names[node])
        if node in self.meshed:
            self.woken[node] = step
        if changed := self._read(node, self._plain_targets(node)):
            self.changes.append((time, node, step, changed))

    def settled(self) -> None:
        """Look at mesh tables after any installations at this instant."""
        if self.tunnels is None:
            return
        installed, self.policy_answers = self.policy_answers, {}
        woken, self.woken = self.woken, {}
        for node in sorted((installed.keys() | woken.keys()) & self.meshed.keys()):
            answers = installed.get(node, {})
            by_cause: dict[
                Cause | ControllerAnswer | None, list[tuple[_Target, _Route]]
            ] = {}
            for target, route in self._read(node, self.meshed[node]):
                mesh, tail = target
                cause = answers.get((mesh, self.model.endpoint(tail))) or woken.get(
                    node
                )
                by_cause.setdefault(cause, []).append((target, route))
            for cause, changed in by_cause.items():
                self.changes.append((self.sim.env.now, node, cause, changed))

    # -- the recorded row -------------------------------------------------------

    def row(self, covered: Fraction) -> dict[str, nm.RecordValue]:
        """The changes within coverage and the steps behind them, causes first."""
        told = _Told(self.model, self.steps)
        # Multiple rounds at an instant can edit the same route. Only the
        # final value at that instant was observable to delivery.
        final = {}
        for time, node, cause, routes in self.changes:
            for target, route in routes:
                final[time, node, target] = cause, route
        groups: dict[
            tuple[SimTime, int, Cause | ControllerAnswer | None],
            list[tuple[_Target, _Route]],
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
            }
            if isinstance(cause, ControllerAnswer):
                change['controller'] = {
                    'cycle': cause.cycle,
                    'read': _number(cause.read),
                    'ready': _number(cause.ready),
                    'events': {}
                    if cause.events is None
                    else {
                        'first': _number(cause.events[0]),
                        'last': _number(cause.events[1]),
                    },
                }
            else:
                change.update(_event(told.origin(cause, self.model.device_names[node])))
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
                **({} if route.protocol is None else {'protocol': route.protocol}),
                **({'decapsulates': True} if route.decapsulates else {}),
                'next_hops': tuple(
                    next_hop(self.model, node, link, weight)
                    for link, weight in route.hops
                ),
                **(
                    {
                        'tunnels': tuple(
                            {
                                **self.model.tunnel_record(tunnel),
                                **(
                                    {
                                        'continuations': tuple(
                                            {'after_links': offset, 'id': identity}
                                            for offset, identity in continuations
                                        )
                                    }
                                    if continuations
                                    else {}
                                ),
                            }
                            for tunnel, _, continuations in route.tunnels
                        ),
                        'tunnel_weights': tuple(
                            _number(weight) for _, weight, _ in route.tunnels
                        ),
                    }
                    if route.tunnels
                    else {}
                ),
                **(
                    {'no_route_weight': _number(route.no_route)}
                    if route.no_route
                    else {}
                ),
                **(
                    {
                        'tunnel_egress': tuple(
                            self.model.request.model.links.reference(link)
                            for link in route.tunnel_egress
                        )
                    }
                    if route.tunnel_egress
                    else {}
                ),
                **(
                    {'tunnel_continuations': route.tunnel_continuations}
                    if route.tunnel_continuations
                    else {}
                ),
            }
            for (mesh, target), route in routes
        )


def _event(event: int | None) -> dict[str, object]:
    return {'cause': 'unknown'} if event is None else {'event': event}


class _Told:
    """Recorded steps: each wait and each message that took time, with its cause."""

    def __init__(self, model: ModelNetwork, steps: Steps) -> None:
        self.model, self.tracker, self.steps = model, steps, steps.rows
        self.rows: list[dict[str, object]] = []
        self._last: dict[int, int | None] = {}

    def origin(self, cause: Cause | None, node: str | None) -> int | None:
        if cause is None or self.tracker.ambiguous(cause.event, node):
            return None
        return cause.event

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
            event = step.cause.event if step.cause is not None else None
            if kind in ('spf', 'fib_update', 'bgp_decision', 'controller'):
                event = self.origin(step.cause, node)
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
                if cast(int | Fraction, self.rows[row]['end'])
                >= cast(int | Fraction, self.rows[last]['start'])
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
