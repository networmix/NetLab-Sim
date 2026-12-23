"""Run the controller of a model's tunnels: read, ask for paths, install."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from typing import TYPE_CHECKING

import netlab_model as nm  # pyright: ignore[reportMissingImports]

from netlab_sim._adapter import MAX_MESHES, CallbackError
from netlab_sim._core import SimTime
from netlab_sim._model import srv6 as sr
from netlab_sim._model.addressing import AddressFamily
from netlab_sim._model.contracts import STATIC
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
    """A cycle whose tunnels are now in every router it reached."""

    cycle: int
    read: Fraction
    removed: tuple[nm.Tunnel, ...]
    added: tuple[nm.Tunnel, ...]


@dataclass(slots=True)
class _Cycle:
    number: int
    read: Fraction
    groups: dict[int, tuple[nm.Tunnel, ...]]
    waiting: dict[int, object] = field(default_factory=dict)
    """The routers still installing, with the groups they forward by meanwhile."""
    heads: bool = False
    """The heads have their groups. Before that, only the joints of long paths."""
    removed: list[nm.Tunnel] = field(default_factory=list)
    added: list[nm.Tunnel] = field(default_factory=list)


_Joint = tuple[int, int, tuple[int, ...]]
"""A router in the middle of a long path, the tail and the links that remain."""


class TunnelControl:
    """The controller of one run and the groups it has put into the routers."""

    def __init__(
        self, model: ModelNetwork, sim: Simulation, controller: Controller
    ) -> None:
        assert model.request.controller is not None
        self.model, self.sim, self.controller = model, sim, controller
        self.clock = model.request.controller
        self.inputs: tuple[object, object] | None = None
        self.answer: dict[int, tuple[nm.Tunnel, ...]] = {}
        self.planned: dict[int, tuple[nm.Tunnel, ...]] = {}
        """The groups of every head once all scheduled installations are done."""
        self.installed: dict[int, tuple[nm.Tunnel, ...]] = {}
        """The groups the routers forward by."""
        self.configured: dict[int, tuple[nm.Tunnel, ...]] = {}
        self.joints: dict[_Joint, tuple[int, sr.LiteralSid]] = {}
        """The color and binding SID of each joint."""
        self.colors = MAX_MESHES
        self.due: list[int] = []
        self.scheduled = 0
        self.queue: list[_Cycle] = []

    # -- reading ----------------------------------------------------------------

    def _read(self) -> tuple[tuple[nm.TopologyEdge, ...], tuple[nm.TunnelOffer, ...]]:
        model, state = self.model, self.sim.state
        topology = []
        for device, port, metric in learned_links(state):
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
            head: tuple(sorted(rows, key=lambda t: (t.mesh, t.tail, t.links)))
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
            self._configure(self.answer)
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

        Return the cycles that every router has now installed.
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
        done = []
        while self.queue and self._progress(self.queue[0]):
            work = self.queue.pop(0)
            if work.removed or work.added:
                done.append(
                    Installed(
                        work.number, work.read, tuple(work.removed), tuple(work.added)
                    )
                )
            if self.queue:
                self._begin(self.queue[0])
        return tuple(done)

    # -- installing -------------------------------------------------------------

    def _arrive(self, work: _Cycle) -> None:
        self.scheduled -= 1
        self.queue.append(work)
        if len(self.queue) == 1:
            self._begin(work)

    def _begin(self, work: _Cycle) -> None:
        """Install the joints of long paths first, for the heads to rely on."""
        self._drop_joints(self.configured, work.groups)
        work.waiting = self._add_joints(work.groups)
        if not work.waiting:
            self._install(work)

    def _install(self, work: _Cycle) -> None:
        for head in sorted(self.configured.keys() | work.groups.keys()):
            old = self.configured.get(head, ())
            new = work.groups.get(head, ())
            work.removed += (tunnel for tunnel in old if tunnel not in new)
            work.added += (tunnel for tunnel in new if tunnel not in old)
        work.waiting = self._configure(work.groups)
        work.heads = True

    def _progress(self, work: _Cycle) -> bool:
        """Whether the cycle is in the tables of every router."""
        for router, before in tuple(work.waiting.items()):
            if self._programs(router) != before or not self._installing(router):
                del work.waiting[router]
                if work.heads:
                    self._set(self.installed, router, work.groups.get(router, ()))
        if work.waiting:
            return False
        if not work.heads:
            self._install(work)
            return not work.waiting
        return True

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

    def _programs(self, router: int) -> object:
        fib = self.sim.state.devices[self.model.device_names[router]].fibs.get(
            AddressFamily.IPV6
        )
        return None if fib is None else fib.policy_programs

    def _installing(self, router: int) -> bool:
        """Whether the router is up and has a table on the way."""
        device = self.sim.state.devices[self.model.device_names[router]]
        outcome = device.resolver_outcomes.get(AddressFamily.IPV6)
        return device.config.enabled and (
            outcome is None
            or outcome.processed_epoch
            != device.resolver_input_epoch.get(AddressFamily.IPV6, 0)
        )

    def _configure(self, groups: dict[int, tuple[nm.Tunnel, ...]]) -> dict[int, object]:
        """Give every head its groups. Return the tables that are to change."""
        waiting = {}
        for head in sorted(self.configured.keys() | groups.keys()):
            tunnels = groups.get(head, ())
            if self.configured.get(head, ()) != tunnels:
                waiting[head] = self._programs(head)
                self._set(self.configured, head, tunnels)
                self._sync(head)
        return waiting

    def _sync(self, router: int) -> None:
        """Replace all groups of a router, the joints included, in one change."""
        groups: dict[tuple[int, int], list[sr.SegmentList]] = defaultdict(list)
        for tunnel in self.configured.get(router, ()):
            color = self.model.meshes.index(tunnel.mesh) + 1
            groups[color, tunnel.tail].append(
                self._segments(router, tunnel.tail, tunnel.links, tunnel.weight)
            )
        for (at, tail, links), (color, _) in self.joints.items():
            if at == router:
                groups[color, tail].append(self._segments(router, tail, links))
        device = self.sim.network.device(self.model.device_names[router])
        device.policy_client().sync(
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
            segments.append(self.joints[node, tail, rest][1])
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

    def _add_joints(
        self, groups: dict[int, tuple[nm.Tunnel, ...]]
    ) -> dict[int, object]:
        waiting = {}
        for joint in self._used_joints(groups):
            if joint not in self.joints:
                router, tail, _ = joint
                waiting.setdefault(router, self._programs(router))
                self.colors += 1
                device = self.sim.network.device(self.model.device_names[router])
                local = device.add_local_sid(
                    sr.END_B6_ENCAPS_RED,
                    structure=sr.F3216_LIB,
                    flavors=sr.NEXT_CSID,
                    policy=(self.colors, self.model.endpoint(tail)),
                )
                sid = sr.LiteralSid(local.sid, local.structure, local.flavors)
                self.joints[joint] = self.colors, sid
        for router in waiting:
            self._sync(router)
        return waiting

    def _drop_joints(self, *used: dict[int, tuple[nm.Tunnel, ...]]) -> None:
        """Remove the joints that no head has needed since the last cycle."""
        needed = {joint for groups in used for joint in self._used_joints(groups)}
        for joint in [joint for joint in self.joints if joint not in needed]:
            _, sid = self.joints.pop(joint)
            device = self.sim.network.device(self.model.device_names[joint[0]])
            device.remove_local_sid(sid.address)
            self._sync(joint[0])

    def forget(self, router: int) -> None:
        """A router that restarts has no groups until the controller's next cycle."""
        for groups in (self.planned, self.installed):
            groups.pop(router, None)
        if self.configured.pop(router, None) is not None:
            self._sync(router)

    @property
    def pending(self) -> bool:
        """Whether the tunnels are due to change, or may be at the next read."""
        return bool(
            self.scheduled
            or self.queue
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
