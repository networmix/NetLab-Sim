"""Run the controller of a model's tunnels: read, ask for paths, install."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from typing import TYPE_CHECKING

import netlab_model as nm  # pyright: ignore[reportMissingImports]

from netlab_sim._adapter import MAX_MESHES, CallbackError
from netlab_sim._agents.open_r import OpenRState, adjacencies
from netlab_sim._core import SimTime
from netlab_sim._model import srv6 as sr
from netlab_sim._model.addressing import AddressFamily
from netlab_sim._model.contracts import STATIC
from netlab_sim._model.forwarding import SRV6_LOCAL
from netlab_sim._model.igp import learned_links

if TYPE_CHECKING:
    from netlab_sim._adapter import ModelNetwork
    from netlab_sim._runtime import Simulation

_LINES = 6
"""The most links in one segment list. A binding SID continues a longer path."""

_ROUNDS = 8
"""How many times the controller may change the tunnels before time zero."""


@dataclass(frozen=True, slots=True)
class ControllerRequest:
    """What the controller knows at one read."""

    cycle: int
    """1 for the first read after time zero, 0 for the reads before it."""
    time: Fraction
    """The offset of the read in the model's time unit, negative before zero."""
    topology: tuple[nm.TopologyEdge, ...]
    """The links that the IGP knows, with its metrics."""
    offers: tuple[nm.TunnelOffer, ...]
    """The traffic every head sends into every mesh toward every tail."""


Controller = Callable[[ControllerRequest], Sequence[nm.Tunnel]]


@dataclass(frozen=True, slots=True)
class Installed:
    """A cycle whose groups, or newer ones, are now in every router it changed."""

    cycle: int
    read: Fraction
    removed: tuple[nm.Tunnel, ...]
    added: tuple[nm.Tunnel, ...]


@dataclass(slots=True, eq=False)
class _Cycle:
    number: int
    read: Fraction
    groups: dict[int, tuple[nm.Tunnel, ...]]
    removed: list[nm.Tunnel] = field(default_factory=list)
    added: list[nm.Tunnel] = field(default_factory=list)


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


def _areas(model: ModelNetwork) -> tuple[tuple[int, ...], ...]:
    """Group routers by connectivity before outages, excluding eBGP links."""
    peers: dict[int, list[int]] = defaultdict(list)
    for wire in model.wires.values():
        if not wire.external:
            peers[wire.a].append(wire.b)
            peers[wire.b].append(wire.a)
    unvisited = set(model.router_rows)
    areas = []
    while unvisited:
        stack = [unvisited.pop()]
        group = []
        while stack:
            node = stack.pop()
            group.append(node)
            for peer in peers[node]:
                if peer in unvisited:
                    unvisited.remove(peer)
                    stack.append(peer)
        areas.append(tuple(sorted(group, key=model.nodes.__getitem__)))
    return tuple(areas)


class TunnelControl:
    """The controller of one run and the groups it has put into the routers."""

    def __init__(
        self, model: ModelNetwork, sim: Simulation, controller: Controller
    ) -> None:
        assert model.request.controller is not None
        self.model, self.sim, self.controller = model, sim, controller
        self.clock = model.request.controller
        self.areas = _areas(model) if model.open_r else ()
        self.origins = (
            dict(zip(model.ips, model.device_names, strict=True))
            if model.open_r
            else {}
        )
        self.inputs: tuple[object, object] | None = None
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
        self.colors = MAX_MESHES
        self.due: list[int] = []
        self.scheduled = 0
        self.open: list[_Cycle] = []
        """The cycles that some router has still to install."""

    # -- reading ----------------------------------------------------------------

    def _links(self) -> Iterator[tuple[str, str, int]]:
        state = self.sim.state
        if not self.model.open_r:
            yield from learned_links(state)
            return
        # One reader per original component. Never fill gaps in its view
        # with newer information learned elsewhere after a partition.
        links = []
        for area in self.areas:
            for node in area:
                device = state.devices[self.model.device_names[node]]
                if not device.config.enabled:
                    continue
                for agent in device.agents.values():
                    if isinstance(agent.state, OpenRState):
                        for origin, edges in adjacencies(agent.state.database).items():
                            links.extend(
                                (self.origins[origin], edge.port, metric)
                                for edge, metric in edges
                            )
                break
        yield from sorted(links)

    def _read(self) -> tuple[tuple[nm.TopologyEdge, ...], tuple[nm.TunnelOffer, ...]]:
        model, state = self.model, self.sim.state
        topology = []
        for device, port, metric in self._links():
            wire = model.ports[port]
            capacity = state.links[wire.id].config.capacity * model.q
            topology.append(
                nm.TopologyEdge(
                    wire.row, model.node_rows[device], metric, _exact(capacity)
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

    def _ask(self, cycle: int, time: Fraction) -> None:
        """Take a reading. Without news the previous answer stands."""
        inputs = self._read()
        if inputs == self.inputs:
            return
        try:
            answer = self.controller(ControllerRequest(cycle, time, *inputs))
        except Exception as error:
            raise CallbackError(error) from error
        self.inputs, self.answer = inputs, self._checked(answer, *inputs)

    def _checked(
        self,
        tunnels: Sequence[nm.Tunnel],
        topology: tuple[nm.TopologyEdge, ...],
        offers: tuple[nm.TunnelOffer, ...],
    ) -> dict[int, tuple[nm.Tunnel, ...]]:
        """The tunnels by head, all of them strict paths over the links given."""
        known = {(edge.link, edge.from_) for edge in topology}
        asked = {(offer.mesh, offer.head, offer.tail) for offer in offers}
        groups: dict[int, list[nm.Tunnel]] = defaultdict(list)
        seen = set()
        for tunnel in tunnels:
            path = tunnel.mesh, tunnel.head, tunnel.tail, tunnel.links
            node, passed = tunnel.head, {tunnel.head}
            for link in tunnel.links:
                if (link, node) not in known:
                    raise ValueError(f'controller: {tunnel} is not a path it was given')
                node = self.model.far_end(link, node)
                if node in passed:
                    raise ValueError(f'controller: {tunnel} passes a router twice')
                passed.add(node)
            if path[:3] not in asked or node != tunnel.tail:
                raise ValueError(f'controller: {tunnel} answers no offer')
            if path in seen or type(tunnel.weight) is not int or tunnel.weight < 1:
                raise ValueError(
                    f'controller: {tunnel} needs a path of its own and a positive weight'
                )
            seen.add(path)
            groups[tunnel.head].append(tunnel)
        return {
            head: tuple(sorted(rows, key=lambda t: (t.mesh, t.tail, self._route(t))))
            for head, rows in groups.items()
        }

    def _route(self, tunnel: nm.Tunnel) -> tuple[tuple[int, int], ...]:
        """The routers of a path, and the link to each. Rows sort as names do.

        The tunnel whose next router sorts first wins a tie, as a next hop does.
        """
        node, hops = tunnel.head, []
        for link in tunnel.links:
            node = self.model.far_end(link, node)
            hops.append((node, link))
        return tuple(hops)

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
            self.installed = dict(self.answer)
        return False

    def start(self) -> None:
        self._schedule_read(1)

    def _schedule_read(self, cycle: int) -> None:
        clock = self.clock
        at = Fraction(clock.phase) + (cycle - 1) * Fraction(clock.period)
        if at < Fraction(self.model.time.horizon):
            self.sim.at(self.model.seconds(at), lambda: self.due.append(cycle))

    def step(self) -> tuple[Installed, ...]:
        """Do what is due once everything else at this instant has happened.

        Return the cycles that no router has still to install.
        """
        for cycle in self.due:
            at = self.model.offset(self.sim.env.now)
            self._ask(cycle, at)
            if self.answer != self.planned:
                self.planned = dict(self.answer)
                self.scheduled += 1
                work = _Cycle(cycle, at, self.answer)
                self.sim.at(
                    self.model.seconds(at + Fraction(self.clock.delay)),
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
                self.given[head] = work, self._give(head, tunnels)
        self._settle()
        busy = {id(work) for work in self.wanted.values()}
        busy |= {id(work) for work, _ in self.given.values()}
        done = [work for work in self.open if id(work) not in busy]
        self.open = [work for work in self.open if id(work) in busy]
        return tuple(
            Installed(work.number, work.read, tuple(work.removed), tuple(work.added))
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
                self.wanted[head] = work
        # A table that is ready at this very instant may have just been
        # installed. It has the groups given before, so look before they change.
        self._settle()
        self._drop_joints()
        self._add_joints({head: work.groups.get(head, ()) for head in self.wanted})

    def _settle(self) -> None:
        """Note the heads whose tables now have the groups given to them."""
        for head, (work, epoch) in sorted(self.given.items()):
            if self._has(head, epoch):
                del self.given[head]
                old = self.installed.get(head, ())
                new = self.configured.get(head, ())
                work.removed += (tunnel for tunnel in old if tunnel not in new)
                work.added += (tunnel for tunnel in new if tunnel not in old)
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

    def _give(self, head: int, tunnels: tuple[nm.Tunnel, ...]) -> int:
        """Give a head its groups. Return the inputs its table must take in."""
        self._set(self.configured, head, tunnels)
        return self._sync(head)

    def _sync(self, router: int) -> int:
        """Replace all groups of a router, the joints included, in one change.

        Return the epoch of the inputs that have it.
        """
        groups: dict[tuple[int, int], list[sr.SegmentList]] = defaultdict(list)
        for tunnel in self.configured.get(router, ()):
            color = self.model.meshes.index(tunnel.mesh) + 1
            groups[color, tunnel.tail].append(
                self._segments(router, tunnel.tail, tunnel.links, tunnel.weight)
            )
        for (at, tail, links), binding in self.joints.items():
            if at == router:
                groups[binding.color, tail].append(self._segments(router, tail, links))
        name = self.model.device_names[router]
        self.sim.network.device(name).policy_client().sync(
            sr.SrPolicy(
                STATIC,
                color,
                self.model.endpoint(tail),
                candidate_paths=(sr.CandidatePath(segment_lists=tuple(lists)),),
                fallback=sr.FALLBACK_DROP,
                validate=False,
            )
            for (color, tail), lists in groups.items()
        )
        inputs = self.sim.state.devices[name].resolver_input_epoch
        return inputs.get(AddressFamily.IPV6, 0)

    def _segments(
        self, node: int, tail: int, links: tuple[int, ...], weight: int = 1
    ) -> sr.SegmentList:
        segments: list[sr.Segment] = []
        for link in links[:_LINES]:
            segments.append(
                sr.AdjSeg(self.model.device_names[node], self.model.wires[link].port)
            )
            node = self.model.far_end(link, node)
        if rest := links[_LINES:]:
            segments.append(self.joints[node, tail, rest].sid)
        segments.append(sr.TermSeg(self.model.device_names[tail]))
        return sr.SegmentList(tuple(segments), weight)

    def _joints_of(self, tunnel: nm.Tunnel) -> list[_Joint]:
        """The joints of a tunnel, the last one first."""
        out = []
        node, links = tunnel.head, tunnel.links
        while len(links) > _LINES:
            for link in links[:_LINES]:
                node = self.model.far_end(link, node)
            links = links[_LINES:]
            out.append((node, tunnel.tail, links))
        return out[::-1]

    def _used_joints(
        self, groups: dict[int, tuple[nm.Tunnel, ...]]
    ) -> dict[_Joint, None]:
        return dict.fromkeys(
            joint
            for _, tunnels in sorted(groups.items())
            for tunnel in tunnels
            for joint in self._joints_of(tunnel)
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
                )
                sid = sr.LiteralSid(local.sid, local.structure, local.flavors)
                self.joints[joint] = _Binding(self.colors, sid)
                changed.add(router)
        for router in sorted(changed):
            self._sync(router)

    def _drop_joints(self) -> None:
        """Remove the joints that no head has, is given or waits for."""
        wanted = {head: work.groups.get(head, ()) for head, work in self.wanted.items()}
        needed = {
            joint
            for groups in (self.installed, self.configured, wanted)
            for joint in self._used_joints(groups)
        }
        for joint in [joint for joint in self.joints if joint not in needed]:
            binding = self.joints.pop(joint)
            device = self.sim.network.device(self.model.device_names[joint[0]])
            device.remove_local_sid(binding.sid.address)
            self._sync(joint[0])

    def forget(self, router: int) -> None:
        """A router that restarts has no groups until the controller's next cycle."""
        for groups in (self.planned, self.installed, self.wanted, self.given):
            groups.pop(router, None)
        if self.configured.pop(router, None) is not None:
            self._sync(router)

    @property
    def pending(self) -> bool:
        """Whether the tunnels are due to change, or may be at the next read."""
        return bool(
            self.scheduled
            or self.wanted
            or self.given
            or self.answer != self.planned
            or self._read() != self.inputs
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
