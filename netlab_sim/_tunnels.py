"""Run the controller of a model's tunnels: read, ask for paths, install."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import TYPE_CHECKING

import netlab_model as nm  # pyright: ignore[reportMissingImports]

from netlab_sim._adapter import MAX_MESHES
from netlab_sim._agents.open_r import OpenRState, Publication, adjacencies
from netlab_sim._base.core import SimTime
from netlab_sim._model import forwarding as fw
from netlab_sim._model import srv6 as sr
from netlab_sim._model.addressing import AddressFamily
from netlab_sim._model.contracts import STATIC
from netlab_sim._model.flows import edge_of_location
from netlab_sim._model.forwarding import SRV6_LOCAL
from netlab_sim._model.igp import learned_links
from netlab_sim._model.state import PMap
from netlab_sim._operations import CallbackError
from netlab_sim.bgp import route_order

if TYPE_CHECKING:
    from netlab_sim._adapter import ModelNetwork
    from netlab_sim._runtime import Simulation

_LINES = 6
"""The most links in one segment list. A binding SID continues a longer path."""

_ROUNDS = 8
"""How many times the controller may change the tunnels before time zero."""


@dataclass(frozen=True, slots=True)
class ControllerRequest:
    """What the controller knows when it reads the network."""

    cycle: int
    """The number of the read: 1 for the first after time zero, 0 for those before."""
    time: Fraction
    """The offset of the read in the model's time unit, negative before zero."""
    topology: tuple[nm.TopologyEdge, ...]
    """The directions of the links that the IGP knows, each with its advertised
    metric, its current capacity and the traffic beside the meshes that is older
    than some mesh."""
    offers: tuple[nm.TunnelOffer, ...]
    """The traffic that each head sends into a mesh toward each tail, including
    what is lost on the way. A zero offer still asks for tunnels."""


Controller = Callable[[ControllerRequest], Sequence[nm.Tunnel]]


@dataclass(frozen=True, slots=True)
class Installed:
    """A cycle whose groups, or newer ones, are now in every router it changed."""

    cycle: int
    read: Fraction
    removed: tuple[nm.Tunnel, ...]
    added: tuple[nm.Tunnel, ...]


@dataclass(frozen=True, slots=True)
class ControllerAnswer:
    """The cycle whose answer supplied a router's new tunnel groups."""

    cycle: int
    read: Fraction
    ready: Fraction
    events: tuple[Fraction, Fraction] | None = None


@dataclass(slots=True, eq=False)
class _Cycle:
    answer: ControllerAnswer
    groups: dict[int, tuple[nm.Tunnel, ...]]
    removed: list[nm.Tunnel] = field(default_factory=list)
    added: list[nm.Tunnel] = field(default_factory=list)
    preceding: dict[int, dict[tuple[str, int, int], tuple[Fraction, Fraction]]] = field(
        default_factory=dict
    )

    def at_head(self, head: int) -> ControllerAnswer:
        prior = self.preceding.get(head)
        current = self.answer.events
        if not prior:
            return self.answer
        first = min(times[0] for times in prior.values())
        last = max(times[1] for times in prior.values())
        events = (
            (first, last) if current is None else (min(first, current[0]), current[1])
        )
        return replace(self.answer, events=events)


_PolicyKey = tuple[int, int]
_PolicyPaths = tuple[tuple[int, tuple[int, ...]], ...] | None


def _policy_paths(program: sr.PolicyProgram | None) -> _PolicyPaths:
    if program is None:
        return None
    return tuple((path[0], path[1]) for path in program.tunnels if path is not None)


_Reading = tuple[tuple[nm.TopologyEdge, ...], tuple[nm.TunnelOffer, ...]]
"""The topology and the offers of a `ControllerRequest`."""

_Signal = tuple[str, int, int] | tuple[str, str, int, int]
_Value = int | Fraction | tuple[tuple[int, int | Fraction], ...]


def _placement_reading(reading: _Reading) -> dict[_Signal, _Value]:
    topology, offers = reading
    values: dict[_Signal, _Value] = {
        ('load', edge.link, edge.from_): edge.loads for edge in topology
    }
    values.update(
        (('offer', offer.mesh, offer.head, offer.tail), offer.rate) for offer in offers
    )
    return values


_Joint = tuple[int, int, tuple[int, ...]]
"""A router in the middle of a long path, the tail and the links that remain."""


@dataclass(frozen=True, slots=True)
class _Binding:
    """What a head needs to continue a path at a joint.

    A color and a SID are never used again for another path, so an older table of
    a head cannot lead traffic to a wrong one.
    """

    color: int
    sid: sr.LiteralSid


@dataclass(frozen=True, slots=True)
class Settled:
    """All that a controller knows while no router has anything left to install."""

    known: _Reading
    groups: dict[int, tuple[nm.Tunnel, ...]]
    joints: dict[_Joint, _Binding]
    colors: int


class TunnelControl:
    """The controller of one run and the groups it has put into the routers."""

    def __init__(
        self,
        model: ModelNetwork,
        sim: Simulation,
        controller: Controller,
        settled: Settled | None = None,
        *,
        record_recovery: bool,
    ) -> None:
        assert model.request.controller is not None
        self.model, self.sim, self.controller = model, sim, controller
        self.record_recovery = record_recovery
        self.clock = model.request.controller
        self.origins = (
            dict(zip(model.ips, model.device_names, strict=True))
            if model.open_r
            else {}
        )
        self.youngest = max(flow.priority for flow in model.flows if flow.mesh)
        """What is not older than this priority cannot change the tunnels."""
        self.known: _Reading | None = None
        """What the answer was computed from."""
        self.answer: dict[int, tuple[nm.Tunnel, ...]] = {}
        self.planned: dict[int, tuple[nm.Tunnel, ...]] = {}
        """The groups of every head once all scheduled installations are done."""
        self.installed: dict[int, tuple[nm.Tunnel, ...]] = {}
        """The groups the routers forward by."""
        self.configured: dict[int, tuple[nm.Tunnel, ...]] = {}
        """The groups the routers have been given. Their next table has them."""
        self.wanted: dict[int, _Cycle] = {}
        """The heads whose new groups wait for a joint, with the newest cycle."""
        self.given: dict[int, tuple[_Cycle, int]] = {}
        """The heads whose table does not have the groups given yet, with the
        cycle that gave them and the inputs that the table must have taken in."""
        self.joints: dict[_Joint, _Binding] = {}
        self._joints_dirty = False
        self._retained_heads: dict[int, fw.Fib] = {}
        """Tables that still use a joint the controller would otherwise remove."""
        self.colors = MAX_MESHES
        self.unchecked = False
        self.due: list[int] = []
        self.scheduled = 0
        self.open: list[_Cycle] = []
        """The cycles that some router has still to install."""
        self._pending_answers: (
            dict[int, dict[_PolicyKey, tuple[ControllerAnswer, _PolicyPaths]]] | None
        ) = None
        self._network_inputs: dict[_Signal, list[tuple[_Value, Fraction]]] = (
            defaultdict(list)
        )
        self._returned_heads: dict[int, Fraction] = {}
        self._placement_before: dict[_Signal, _Value] | None = None
        if settled is not None:
            self.known, self.colors = settled.known, settled.colors
            self.answer = dict(settled.groups)
            self.planned = dict(settled.groups)
            self.installed = dict(settled.groups)
            self.configured = dict(settled.groups)
            self.joints = dict(settled.joints)

    def settled(self) -> Settled:
        """What a run that starts from the same network needs to go on from here."""
        assert self.known is not None
        assert self.answer == self.planned == self.installed == self.configured
        assert not (self.wanted or self.given or self.due or self.open)
        assert not (self.scheduled or self.unchecked)
        return Settled(self.known, dict(self.answer), dict(self.joints), self.colors)

    def _checkpoint_start(self) -> Settled | None:
        """Export only a state the settled constructor can restore in full."""
        fields = (
            'model sim controller record_recovery clock origins youngest known answer '
            'planned installed '
            'configured wanted given joints _joints_dirty _retained_heads '
            'colors unchecked due scheduled open '
            '_pending_answers _network_inputs _returned_heads _placement_before'
        )
        if (
            vars(self).keys() != set(fields.split())
            or self.known is None
            or self.answer != self.planned
            or self.planned != self.installed
            or self.installed != self.configured
            or self.wanted
            or self.given
            or self.due
            or self.open
            or self._joints_dirty
            or self._retained_heads
            or self.scheduled
            or self.unchecked
            or tuple(self.installed) != tuple(self.answer)
            or self._pending_answers is not None
            or self._network_inputs
            or self._returned_heads
            or self._placement_before is not None
        ):
            return None
        return self.settled()

    # -- reading ----------------------------------------------------------------

    def _links(self) -> Iterator[tuple[str, str, int]]:
        state = self.sim.state
        if not self.model.open_r:
            yield from learned_links(state)
            return
        # Select whole publications before matching the two ends of a link.
        # An empty edge list supersedes every older edge from that router.
        latest: dict[int, Publication] = {}
        for node in self.model.router_rows:
            device = state.devices[self.model.device_names[node]]
            if not device.config.enabled:
                continue
            for agent in device.agents.values():
                if isinstance(agent.state, OpenRState):
                    for key, pub in agent.state.database.items():
                        prior = latest.get(key)
                        if prior is None or pub.newer_than(prior):
                            latest[key] = pub
        yield from sorted(
            (self.origins[origin], edge.port, metric)
            for origin, edges in adjacencies(PMap(latest)).items()
            for edge, metric in edges
        )

    def _loads(self) -> dict[int, dict[int, int]]:
        """Units beside the meshes by direction and priority."""
        placement = self.sim.state.placement
        assert placement is not None
        carried: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))
        for flow in self.model.flows:
            if flow.mesh or flow.priority >= self.youngest:
                continue
            demand = placement.demands[flow.id]
            for edge, units in demand.edges:
                carried[edge][flow.priority] += round(units)
            for reason, where, units in demand.drops:
                edge = edge_of_location(where)
                if edge is not None and reason != fw.LOOP:
                    carried[edge][flow.priority] -= round(units)
        return carried

    def _read(self) -> _Reading:
        model, state = self.model, self.sim.state
        carried = self._loads()
        topology = []
        for device, port, metric in self._links():
            wire = model.ports[port]
            link, node = state.links[wire.id], model.node_rows[device]
            loads = carried.get(2 * link.index + (node != wire.a), {})
            topology.append(
                nm.TopologyEdge(
                    wire.row,
                    node,
                    metric,
                    _exact(link.config.capacity * model.q),
                    tuple(
                        (priority, _exact(units * model.q))
                        for priority, units in sorted(loads.items())
                        if units
                    ),
                )
            )
        assert state.placement is not None
        sent: dict[tuple[str, int, int], int] = defaultdict(int)
        for flow in model.flows:
            if not flow.mesh:
                continue
            for group in state.placement.demands[flow.id].policies:
                if group.color <= MAX_MESHES:
                    key = group.device, group.color, group.endpoint
                    lost = sum(units for _, _, units in group.drops)
                    sent[key] += round(group.delivered + lost)
        offers = tuple(
            nm.TunnelOffer(
                model.meshes[mesh - 1],
                head,
                tail,
                _exact(
                    sent[model.device_names[head], mesh, model.endpoint(tail)] * model.q
                ),
            )
            for mesh, head, tail in model.tunnel_pairs
        )
        return tuple(topology), offers

    def network_changed(
        self, before: nm.EffectiveTimeCase, after: nm.EffectiveTimeCase
    ) -> None:
        """Keep the physical event time until its carrier is visible to a read."""
        if self._pending_answers is None:
            return
        at = self.model.offset(self.sim.env.now)
        model = self.model
        old_down, new_down = model.links_down(before), model.links_down(after)
        old_excluded, new_excluded = before.drains.exclude, after.drains.exclude
        old_metrics, new_metrics = (
            {(row, node): metric for row, node, metric in case.drains.metric}
            for case in (before, after)
        )
        for row, wire in model.wires.items():
            directions = ((row, wire.a), (row, wire.b))
            for direction, ((link, node), base) in enumerate(
                zip(directions, wire.metrics, strict=True)
            ):
                if not wire.present & (1 << direction):
                    continue
                old_up = row not in old_down and not self._excluded(
                    old_excluded, link, node
                )
                new_up = row not in new_down and not self._excluded(
                    new_excluded, link, node
                )
                if old_up != new_up:
                    self._network_inputs['up', link, node].append((int(new_up), at))
                old = old_metrics.get((link, node), base)
                new = new_metrics.get((link, node), base)
                if model.open_r:
                    peer = wire.b if node == wire.a else wire.a
                    peer_base = wire.metrics[1 - direction]
                    old = max(old, old_metrics.get((link, peer), peer_base))
                    new = max(new, new_metrics.get((link, peer), peer_base))
                if old != new:
                    self._network_inputs['metric', link, node].append((new, at))
        if (
            before.capacities != after.capacities
            or before.failures.circuits != after.failures.circuits
        ):
            old_caps, new_caps = (
                nm.case_capacities(
                    model.request.model,
                    model.request.network,
                    case.failures.circuits,
                    case.capacities,
                )
                for case in (before, after)
            )
            for row in old_caps.keys() | new_caps.keys():
                if row not in model.wires:
                    continue
                wire = model.wires[row]
                base = _exact(wire.capacity * model.q)
                old = (
                    _exact(
                        model._capacity(row, tuple(map(Fraction, old_caps[row])))
                        * model.q
                    )
                    if row in old_caps
                    else base
                )
                new = (
                    _exact(
                        model._capacity(row, tuple(map(Fraction, new_caps[row])))
                        * model.q
                    )
                    if row in new_caps
                    else base
                )
                if old != new:
                    for node in (wire.a, wire.b):
                        self._network_inputs['capacity', row, node].append((new, at))
        if self._placement_before is None and (
            before.drains != after.drains
            or any(
                getattr(before.failures, field) != getattr(after.failures, field)
                for field in ('drop_nodes', 'drop_links', 'drop_edges')
            )
        ):
            self._placement_before = _placement_reading(self._read())

    @staticmethod
    def _excluded(targets: nm.ActionTargets, link: int, node: int) -> bool:
        return (
            node in targets.nodes
            or link in targets.links
            or (link, node) in targets.edges
        )

    def _placement_changed(self) -> None:
        before, self._placement_before = self._placement_before, None
        if before is None:
            return
        after = _placement_reading(self._read())
        at = self.model.offset(self.sim.env.now)
        for key in before.keys() & after.keys():
            if before[key] != after[key]:
                self._network_inputs[key] = [(after[key], at)]

    @staticmethod
    def _signals(reading: _Reading) -> dict[_Signal, _Value]:
        values = _placement_reading(reading)
        for edge in reading[0]:
            values['up', edge.link, edge.from_] = 1
            values['metric', edge.link, edge.from_] = edge.metric
            values['capacity', edge.link, edge.from_] = edge.capacity
        return values

    def _observed(self, inputs: _Reading) -> tuple[Fraction, Fraction] | None:
        """Events that became visible in the inputs of this read."""
        if not self._network_inputs:
            return None
        assert self.known is not None
        old, new = self._signals(self.known), self._signals(inputs)
        seen: set[Fraction] = set()
        for key, pending in tuple(self._network_inputs.items()):
            default = 0 if key[0] == 'up' else None
            value = new.get(key, default)
            # An unchanged publication may still be older than every pending transition.
            if value != old.get(key, default):
                for index in range(len(pending) - 1, -1, -1):
                    expected, at = pending[index]
                    if value == expected:
                        seen.add(at)
                        del pending[: index + 1]
                        break
            if not pending or key[0] in ('load', 'offer'):
                # Placement is sampled directly, without delayed publication.
                del self._network_inputs[key]
        return (min(seen), max(seen)) if seen else None

    def _ask(self, cycle: int, time: Fraction) -> tuple[Fraction, Fraction] | None:
        """Take a reading. Without news the previous answer stands."""
        inputs = self._read()
        observed = self._observed(inputs)
        if inputs == self.known:
            return None
        try:
            answer = self.controller(ControllerRequest(cycle, time, *inputs))
        except Exception as error:
            raise CallbackError(error) from error
        self.answer = self._checked(answer, *inputs)
        self.known = inputs
        return observed

    def _checked(
        self,
        tunnels: Sequence[nm.Tunnel],
        topology: tuple[nm.TopologyEdge, ...],
        offers: tuple[nm.TunnelOffer, ...],
    ) -> dict[int, tuple[nm.Tunnel, ...]]:
        """The tunnels by head, all of them strict paths over the links given."""
        counts = {
            policy.mesh: policy.count or 0
            for policy in self.model.request.forwarding_models
            if policy.mesh is not None
        }
        known = {(edge.link, edge.from_) for edge in topology}
        asked = {(offer.mesh, offer.head, offer.tail) for offer in offers}
        groups: dict[int, list[nm.Tunnel]] = defaultdict(list)
        seen = set()
        for tunnel in tunnels:
            if (
                type(tunnel) is not nm.Tunnel
                or type(tunnel.links) is not tuple
                or type(tunnel.lsps) is not tuple
                or type(tunnel.mesh) is not str
                or type(tunnel.head) is not int
                or type(tunnel.tail) is not int
            ):
                raise TypeError(
                    'controller: expected a Tunnel with immutable links and LSPs'
                )
            path = tunnel.mesh, tunnel.head, tunnel.tail, tunnel.links
            node, passed = tunnel.head, {tunnel.head}
            for link in tunnel.links:
                if type(link) is not int:
                    raise TypeError(
                        f'controller: expected a link id of type int, got {type(link).__name__}'
                    )
                if (link, node) not in known:
                    raise ValueError(f'controller: {tunnel} is not a path it was given')
                node = self.model.far_end(link, node)
                if node in passed:
                    raise ValueError(f'controller: {tunnel} passes a router twice')
                passed.add(node)
            if path[:3] not in asked or node != tunnel.tail:
                raise ValueError(f'controller: {tunnel} answers no offer')
            # A bool is an int in Python, but no number of an LSP.
            if any(
                type(number) is not int or not 0 <= number < counts[tunnel.mesh]
                for number in tunnel.lsps
            ):
                raise ValueError(
                    f'controller: {tunnel} needs LSP numbers from 0 to '
                    f'{counts[tunnel.mesh] - 1}, as its mesh has no others'
                )
            numbers = {(*path[:3], number) for number in tunnel.lsps}
            if (
                path in seen
                or not tunnel.lsps
                or len(numbers) < len(tunnel.lsps)
                or not seen.isdisjoint(numbers)
            ):
                raise ValueError(
                    f'controller: {tunnel} needs a path and LSP numbers of its own'
                )
            seen |= {path, *numbers}
            groups[tunnel.head].append(tunnel)
        return {
            head: tuple(
                sorted(
                    rows,
                    key=lambda t: (
                        t.mesh,
                        t.tail,
                        route_order(t.head, t.links, self.model.far_end),
                    ),
                )
            )
            for head, rows in groups.items()
        }

    # -- the clock --------------------------------------------------------------

    def prepare(self, start: SimTime) -> bool:
        """Reach the tunnels of the healthy network before time zero.

        Return False if they still change after every permitted read.
        """
        for step in range(1, _ROUNDS + 1):
            at = start * Fraction(_ROUNDS + 1 - step, _ROUNDS + 1)
            self.sim.run_until(at)
            self._ask(0, self.model.offset(at))
            if self.answer == self.installed:
                self.planned = dict(self.installed)
                return True
            self._add_joints(self.answer)
            for head in sorted(self.configured.keys() | self.answer.keys()):
                self._give(head, self.answer.get(head, ()))
            self._check()
            self.installed = dict(self.answer)
        return False

    def start(self) -> None:
        self._schedule_read(1)

    def watch_installations(self) -> None:
        self._pending_answers = {}

    def installed_answer(
        self, head: int, key: _PolicyKey, program: sr.PolicyProgram | None
    ) -> ControllerAnswer | None:
        """Consume the answer whose policy has reached the installed FIB."""
        assert self._pending_answers is not None
        pending = self._pending_answers.get(head)
        if pending is None or key not in pending:
            return None
        answer, expected = pending[key]
        if _policy_paths(program) == expected:
            del pending[key]
            return answer
        return None

    def _schedule_read(self, cycle: int) -> None:
        clock = self.clock
        at = Fraction(clock.phase) + (cycle - 1) * Fraction(clock.period)
        if at < Fraction(self.model.time.horizon):
            self.sim.at(self.model.seconds(at), lambda: self.due.append(cycle))

    def step(self) -> tuple[Installed, ...]:
        """Do what is due once everything else at this instant has happened.

        Return the cycles that no router has still to install.
        """
        self._placement_changed()
        for cycle in self.due:
            at = self.model.offset(self.sim.env.now)
            events = self._ask(cycle, at)
            returned, self._returned_heads = self._returned_heads, {}
            if self.answer != self.planned:
                returns = [
                    returned[head]
                    for head in self.answer.keys() & returned.keys()
                    if head not in self.planned
                ]
                if returns:
                    returns.extend(events or ())
                    events = min(returns), max(returns)
                self.planned = dict(self.answer)
                self.scheduled += 1
                ready = at + Fraction(self.clock.delay)
                work = _Cycle(ControllerAnswer(cycle, at, ready, events), self.answer)
                self.sim.at(
                    self.model.seconds(ready),
                    lambda work=work: self._arrive(work),
                )
            self._schedule_read(cycle + 1)
        self.due.clear()
        self._settle()
        for head, work in sorted(self.wanted.items()):
            tunnels = work.groups.get(head, ())
            if all(map(self._continues, self._used_joints({head: tunnels}))):
                # The next table has the new groups in place of any given before.
                del self.wanted[head]
                if head in self.given:
                    self._retain(head, self.given[head][0], work)
                self.given[head] = work, self._give(head, tunnels, work)
        self._settle()
        if self._joints_dirty or (
            self._retained_heads
            and any(
                self._head_fib(head) is not fib
                for head, fib in self._retained_heads.items()
            )
        ):
            self._drop_joints()
        self._check()
        busy = {id(work) for work in self.wanted.values()}
        busy |= {id(work) for work, _ in self.given.values()}
        done = [work for work in self.open if id(work) not in busy]
        self.open = [work for work in self.open if id(work) in busy]
        return tuple(
            Installed(
                work.answer.cycle,
                work.answer.read,
                tuple(work.removed),
                tuple(work.added),
            )
            for work in done
            if work.removed or work.added
        )

    # -- installing -------------------------------------------------------------

    def _arrive(self, work: _Cycle) -> None:
        """Take a cycle's groups. Each head installs its own as soon as it can."""
        self.scheduled -= 1
        self.open.append(work)
        for head in sorted(
            self.configured.keys() | self.wanted.keys() | work.groups.keys()
        ):
            tunnels = work.groups.get(head, ())
            if tunnels == self.configured.get(head, ()):
                self.wanted.pop(head, None)
            elif (
                head not in self.wanted
                or self.wanted[head].groups.get(head, ()) != tunnels
            ):
                if head in self.wanted:
                    self._retain(head, self.wanted[head], work)
                self.wanted[head] = work
        # A table that is ready at this very instant may have just been
        # installed. It has the groups given before, so look before they change.
        self._settle()
        self._drop_joints()
        self._add_joints({head: work.groups.get(head, ()) for head in self.wanted})
        self._check()

    def _retain(self, head: int, prior: _Cycle, work: _Cycle) -> None:
        """Keep the cause while the installed path still matches neither answer."""
        preceding = prior.preceding.get(head, {})
        if prior.answer.events is None and not preceding:
            return

        def by_lsp(
            tunnels: tuple[nm.Tunnel, ...],
        ) -> dict[tuple[str, int, int], tuple[int, ...]]:
            return {
                (tunnel.mesh, tunnel.tail, lsp): tunnel.links
                for tunnel in tunnels
                for lsp in tunnel.lsps
            }

        installed = by_lsp(self.installed.get(head, ()))
        earlier = by_lsp(prior.groups.get(head, ()))
        latest = by_lsp(work.groups.get(head, ()))
        for target in earlier.keys() | installed.keys():
            if installed.get(target) not in (earlier.get(target), latest.get(target)):
                events = preceding.get(target, prior.answer.events)
                if events is not None:
                    pending = work.preceding.setdefault(head, {})
                    pending[target] = min(pending.get(target, events), events)

    def _settle(self) -> None:
        """Note the heads whose tables now have the groups given to them."""
        for head, (work, epoch) in sorted(self.given.items()):
            if self._has(head, epoch):
                del self.given[head]
                old = self.installed.get(head, ())
                new = self.configured.get(head, ())
                removed = tuple(tunnel for tunnel in old if tunnel not in new)
                added = tuple(tunnel for tunnel in new if tunnel not in old)
                # A superseded plan may have needed bindings without ever
                # changing the installed group.
                if self.joints:
                    self._joints_dirty = True
                work.removed.extend(removed)
                work.added.extend(added)
                self._set(self.installed, head, new)

    def _has(self, router: int, epoch: int) -> bool:
        """Whether a router's table has taken in its inputs up to an epoch.

        Nothing waits for a router that is down.
        """
        device = self.sim.state.devices[self.model.device_names[router]]
        outcome = device.resolver_outcomes.get(AddressFamily.IPV6)
        return not device.config.enabled or (
            outcome is not None and outcome.processed_epoch >= epoch
        )

    @staticmethod
    def _set(
        groups: dict[int, tuple[nm.Tunnel, ...]],
        head: int,
        tunnels: tuple[nm.Tunnel, ...],
    ) -> None:
        if tunnels:
            groups[head] = tunnels
        else:
            groups.pop(head, None)

    def _continues(self, joint: _Joint) -> bool:
        """Whether the table of a joint's router has its SID and its policy.

        They can come apart: a SID waits for an SPF run that is under way.
        """
        router, tail, _ = joint
        device = self.sim.state.devices[self.model.device_names[router]]
        if not device.config.enabled:
            return True
        binding, fib = self.joints[joint], device.fibs.get(AddressFamily.IPV6)
        return (
            fib is not None
            and (binding.color, self.model.endpoint(tail)) in fib.policy_programs
            and (entry := fib.lookup(binding.sid.address)) is not None
            and entry.action == SRV6_LOCAL
        )

    def _policy_key(self, tunnel: nm.Tunnel) -> _PolicyKey:
        return self.model.meshes.index(tunnel.mesh) + 1, self.model.endpoint(
            tunnel.tail
        )

    def _expect_installation(
        self, head: int, tunnels: tuple[nm.Tunnel, ...], answer: ControllerAnswer
    ) -> None:
        assert self._pending_answers is not None
        paths = []
        for groups in (self.configured.get(head, ()), tunnels):
            by_policy: dict[_PolicyKey, list[tuple[int, tuple[int, ...]]]] = (
                defaultdict(list)
            )
            for tunnel in groups:
                by_policy[self._policy_key(tunnel)].extend(
                    (lsp, tunnel.links) for lsp in tunnel.lsps
                )
            paths.append({key: tuple(sorted(lsps)) for key, lsps in by_policy.items()})

        old, new = paths
        pending = self._pending_answers.setdefault(head, {})
        fib = self._head_fib(head)
        # A new answer takes over the whole pending write, including policies
        # that it keeps from an earlier answer.
        for key in old.keys() | new.keys() | pending.keys():
            expected = new.get(key)
            if expected != old.get(key) or key in pending:
                program = fib.policy_programs.get(key) if fib is not None else None
                if expected == _policy_paths(program):
                    pending.pop(key, None)
                else:
                    pending[key] = answer, expected

    def _give(
        self, head: int, tunnels: tuple[nm.Tunnel, ...], work: _Cycle | None = None
    ) -> int:
        """Give a head its groups. Return the inputs its table must take in."""
        if self._pending_answers is not None and work is not None:
            self._expect_installation(head, tunnels, work.at_head(head))
        self._set(self.configured, head, tunnels)
        return self._sync(head)

    def _sync(self, router: int) -> int:
        """Replace all groups of a router, the joints included, in one change.

        Return the epoch of the inputs that have it.
        """
        groups: dict[tuple[int, int], list[sr.SegmentList]] = defaultdict(list)
        bindings = {}
        lsps = [
            (number, self.model.meshes.index(tunnel.mesh) + 1, tunnel)
            for tunnel in self.configured.get(router, ())
            for number in tunnel.lsps
        ]
        # The order of the lists is that of the LSPs, which share units by it.
        for number, color, tunnel in sorted(lsps, key=lambda lsp: lsp[:2]):
            groups[color, tunnel.tail].append(
                self._segments(router, tunnel.tail, tunnel.links, number)
            )
        for (at, tail, links), binding in self.joints.items():
            if at == router:
                key = binding.color, tail
                groups[key].append(self._segments(router, tail, links))
                if self.record_recovery:
                    bindings[key] = binding.sid.address
        name = self.model.device_names[router]
        policies = [
            sr.SrPolicy(
                STATIC,
                color,
                self.model.endpoint(tail),
                candidate_paths=(sr.CandidatePath(segment_lists=tuple(lists)),),
                fallback=sr.FALLBACK_DROP,
                validate=False,
                continuation_sid=bindings.get((color, tail)),
            )
            for (color, tail), lists in groups.items()
        ]
        self.sim.network.device(name).policy_client().sync(policies, check=False)
        self.unchecked = True
        inputs = self.sim.state.devices[name].resolver_input_epoch
        return inputs.get(AddressFamily.IPV6, 0)

    def _check(self) -> None:
        """Validate what the routers of one instant were given, all together."""
        if self.unchecked:
            sr.require_valid(self.sim.state)
            self.unchecked = False

    def _segments(
        self, node: int, tail: int, links: tuple[int, ...], lsp: int | None = None
    ) -> sr.SegmentList:
        tunnel = None
        if lsp is not None:
            continuations = ()
            if self.record_recovery:
                continuations = tuple(
                    (len(links) - len(joint[2]), self.joints[joint].color)
                    for joint in reversed(self._joints_of(node, tail, links))
                )
            tunnel = lsp, links, continuations
        segments: list[sr.Segment] = []
        for link in links[:_LINES]:
            segments.append(
                sr.AdjSeg(self.model.device_names[node], self.model.wires[link].port)
            )
            node = self.model.far_end(link, node)
        if rest := links[_LINES:]:
            segments.append(self.joints[node, tail, rest].sid)
        segments.append(sr.TermSeg(self.model.device_names[tail]))
        return sr.SegmentList(tuple(segments), tunnel=tunnel)

    def _joints_of(self, node: int, tail: int, links: tuple[int, ...]) -> list[_Joint]:
        """The joints of a tunnel, the last one first."""
        out = []
        while len(links) > _LINES:
            for link in links[:_LINES]:
                node = self.model.far_end(link, node)
            links = links[_LINES:]
            out.append((node, tail, links))
        return out[::-1]

    def _used_joints(
        self, groups: dict[int, tuple[nm.Tunnel, ...]]
    ) -> dict[_Joint, None]:
        return dict.fromkeys(
            joint
            for _, tunnels in sorted(groups.items())
            for tunnel in tunnels
            for joint in self._joints_of(tunnel.head, tunnel.tail, tunnel.links)
        )

    def _add_joints(self, groups: dict[int, tuple[nm.Tunnel, ...]]) -> None:
        changed = set()
        for joint in self._used_joints(groups):
            if joint not in self.joints:
                router, tail, _ = joint
                self.colors += 1
                device = self.sim.network.device(self.model.device_names[router])
                local = device.add_local_sid(
                    sr.END_B6_ENCAPS_RED,
                    structure=sr.F3216_LIB,
                    flavors=sr.NEXT_CSID,
                    policy=(self.colors, self.model.endpoint(tail)),
                    check=False,
                )
                sid = sr.LiteralSid(local.sid, local.structure, local.flavors)
                self.joints[joint] = _Binding(self.colors, sid)
                changed.add(router)
        for router in sorted(changed):
            self._sync(router)

    def _head_fib(self, head: int) -> fw.Fib | None:
        return self.sim.state.devices[self.model.device_names[head]].fibs.get(
            AddressFamily.IPV6
        )

    def _drop_joints(self) -> None:
        """Withdraw bindings only after every head has stopped referring to them."""
        self._joints_dirty = False
        self._retained_heads.clear()
        if not self.joints:
            return
        wanted = {head: work.groups.get(head, ()) for head, work in self.wanted.items()}
        needed = {
            joint
            for groups in (self.installed, self.configured, wanted)
            for joint in self._used_joints(groups)
        }
        unused = self.joints.keys() - needed
        if not unused:
            return
        # A stopped head may acknowledge an answer while retaining an older FIB.
        # A returning head can forward by that FIB before it installs a new one.
        for head in self.model.router_rows:
            if (fib := self._head_fib(head)) is None:
                continue
            for (color, endpoint), program in fib.policy_programs.items():
                if color > MAX_MESHES or not program.tunnels:
                    continue
                tail = self.model.tail(endpoint)
                for path in program.tunnels:
                    if path is None or len(path[1]) <= _LINES:
                        continue
                    retained = unused.intersection(self._joints_of(head, tail, path[1]))
                    if retained:
                        self._retained_heads[head] = fib
                        unused.difference_update(retained)
            if not unused:
                return
        changed = set()
        for joint in tuple(self.joints):
            if joint not in unused:
                continue
            binding = self.joints.pop(joint)
            router = joint[0]
            device = self.sim.network.device(self.model.device_names[router])
            device.remove_local_sid(binding.sid.address)
            changed.add(router)
        for router in sorted(changed):
            self._sync(router)

    def forget(self, router: int) -> None:
        """Withdraw a returning router's groups until the controller answers again."""
        if self._pending_answers is not None and (
            router in self.planned
            or router in self.installed
            or router in self._returned_heads
        ):
            self._returned_heads[router] = self.model.offset(self.sim.env.now)
        # A plan waiting for its binding may be the only reference to it.
        if self.joints:
            self._joints_dirty = True
        for groups in (self.planned, self.installed, self.wanted, self.given):
            groups.pop(router, None)
        if groups := self.configured.pop(router, None):
            if self._pending_answers is not None and router in self._pending_answers:
                pending = self._pending_answers[router]
                for tunnel in groups:
                    pending.pop(self._policy_key(tunnel), None)
            self._sync(router)
            self._check()

    @property
    def pending(self) -> bool:
        """Whether the tunnels are due to change, or may be at the next read."""
        return bool(
            self.scheduled
            or self.wanted
            or self.given
            or self.answer != self.planned
            or self._read() != self.known
        )

    # -- failures ---------------------------------------------------------------

    def over(
        self, mesh: int, sender: int, edge: int
    ) -> Iterator[tuple[nm.Tunnel, bool, bool]]:
        """The tunnels of a mesh that a router sends over an edge.

        With each, whether the router is its head and whether the same group has
        a tunnel over another first link.
        """
        for head, tunnels in self.installed.items():
            for tunnel in tunnels:
                node = head
                if tunnel.mesh != self.model.meshes[mesh - 1]:
                    continue
                for link in tunnel.links:
                    wire = self.model.wires[link]
                    index = self.sim.state.links[wire.id].index
                    if node == sender and index == edge // 2:
                        others = any(
                            other.links[0] != tunnel.links[0]
                            for other in tunnels
                            if (other.mesh, other.tail) == (tunnel.mesh, tunnel.tail)
                        )
                        yield tunnel, node == head, others
                    node = self.model.far_end(link, node)

    def broken(
        self, before: Iterable[int], after: Iterable[int]
    ) -> tuple[tuple[nm.Tunnel, int], ...]:
        """The tunnels in use that have just failed, with the first link down."""
        was, now = set(before), set(after)
        out = []
        for head in sorted(self.installed):
            for tunnel in self.installed[head]:
                if was.isdisjoint(tunnel.links):
                    first = next((link for link in tunnel.links if link in now), None)
                    if first is not None:
                        out.append((tunnel, first))
        return tuple(out)


def _exact(value: Fraction) -> int | Fraction:
    return value.numerator if value.denominator == 1 else value


__all__ = ['Controller', 'ControllerRequest', 'Installed', 'TunnelControl']
