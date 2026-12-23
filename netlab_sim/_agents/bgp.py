"""A BGP speaker for one router (RFC 4271, RFC 7938).

``docs/reference.md`` says what it does and what it leaves out.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from netlab_sim._core import SimTime
from netlab_sim._model import contracts as c
from netlab_sim._model.interfaces import IfKind, OperState
from netlab_sim._model.routing import Nexthop, Route
from netlab_sim._model.srv6 import PolicyByClass
from netlab_sim._model.state import PMap, empty_pmap

_CLIENT = c.ClientId('bgp', 0)
_PORT = 179
_MAX_ASN = (1 << 32) - 1
_EXTERNAL_DISTANCE, _INTERNAL_DISTANCE = 20, 200

Prefix = tuple[int, int]
Peer = str | int
"""The local port of an external peer or the loopback of an internal one."""


@dataclass(frozen=True, slots=True)
class TunnelSteering:
    """Prefixes that the routers of an AS reach through tunnels.

    Their next hop is a second loopback of the router where traffic leaves the
    AS. It is followed through the IGP like the first, so BGP does not notice
    a broken tunnel.
    """

    loopback: int
    """This router's second loopback."""
    prefixes: frozenset[Prefix]
    ends: PMap[int, int]
    """The tunnel end, an IPv6 address, behind every second loopback of the AS."""
    colors: tuple[tuple[int, int], ...]
    """``(DSCP, color)``: the class of traffic picks the tunnels, not the route."""
    local: Prefix | None = None
    """The prefix among them that this router itself receives."""


@dataclass(frozen=True, slots=True)
class BgpConfig:
    asn: int
    loopback: int
    """The IPv4 address this router advertises and gives as an internal next hop."""
    ports: tuple[str, ...] = ()
    mesh: tuple[int, ...] = ()
    """Loopbacks of the other routers of this AS."""
    multipath: bool = True
    """Forward over every path that is equal up to the IGP cost, not just one."""
    drain_asn: int = _MAX_ASN - 1
    """The number that lengthens a drained router's paths inside its AS.

    No router may use it as its own. Among equal paths it counts as larger than
    any AS number, so its value does not affect the choice.
    """
    decision_delay: SimTime = 0
    """From noticing a change to a new table and the UPDATEs that report it."""
    tunnels: TunnelSteering | None = None
    active_ports: frozenset[str] | None = None
    """External ports to open locally. By default the lower address opens."""

    def __post_init__(self) -> None:
        for name in ('asn', 'drain_asn'):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= _MAX_ASN:
                raise ValueError(f'{name} must be a whole number from 1 to {_MAX_ASN}')
        if self.asn == self.drain_asn:
            raise ValueError('drain_asn must differ from asn')
        if self.loopback in self.mesh:
            raise ValueError('mesh lists the other routers, not this one')
        if len({*self.ports, *self.mesh}) != len(self.peers):
            raise ValueError('ports and mesh must not repeat a peer')

    @property
    def peers(self) -> tuple[Peer, ...]:
        """Every peer. Of equal paths, the one from the earlier peer is advertised."""
        return self.ports + self.mesh


@dataclass(frozen=True, slots=True)
class Path:
    as_path: tuple[int, ...] = ()
    local_pref: int = 100
    next_hop: int | None = None
    """The loopback of the router where traffic leaves the AS, None on a port."""


@dataclass(frozen=True, slots=True)
class Update:
    withdrawn: tuple[Prefix, ...]
    routes: tuple[tuple[Prefix, Path], ...]


@dataclass(frozen=True, slots=True)
class Cease:
    """The last message on a connection. Its port went down and came back."""


@dataclass(frozen=True, slots=True)
class Session:
    connection: int
    address: int
    """The peer's address."""
    since: SimTime
    """When it was established."""
    learned: PMap[Prefix, Path] = field(default_factory=empty_pmap)
    sent: PMap[Prefix, Path] = field(default_factory=empty_pmap)


@dataclass(frozen=True, slots=True)
class BgpState:
    sessions: PMap[Peer, Session] = field(default_factory=empty_pmap)
    ended: frozenset[int] = frozenset()
    """Connections given up when their port went down. The Cease waits for it."""
    held: tuple[c.Delivery | c.SessionEvent, ...] = ()
    """Messages the router had not handled when it went off."""


def _track(address: int) -> c.NhtKey:
    return c.NhtKey(_CLIENT, 4, address, igp_loopback=True)


@dataclass(frozen=True, slots=True, init=False)
class BgpAgent:
    config: c.AgentConfig
    client: c.ClientId
    profile: c.ClientProfile

    def __init__(self, config: BgpConfig) -> None:
        object.__setattr__(self, 'client', _CLIENT)
        object.__setattr__(
            self, 'profile', c.ClientProfile(_CLIENT, _EXTERNAL_DISTANCE)
        )
        object.__setattr__(
            self,
            'config',
            c.AgentConfig(
                run_delay=config.decision_delay,
                processing_delay=0,
                params=config,
                # An installation is no news, so it must not start a decision.
                route_results=False,
            ),
        )

    def subscriptions(self) -> tuple[c.Path, ...]:
        # What the router notices, so its own stop does not start a decision.
        paths: list[c.Path] = [
            ('config', 'enabled_since'),
            ('config', 'as_path_prepend'),
            ('neighbors',),
        ]
        for port in self.config.params.ports:
            paths.append(('interfaces', port, 'config'))
            paths.append(('interfaces', port, 'oper', 'carrier_effective'))
        return tuple(paths)

    def on_init(self, ctx: c.AgentContext) -> c.AgentOutput:
        cfg: BgpConfig = self.config.params
        output = self._run(ctx, BgpState(), ())
        hops = list(cfg.mesh)
        if cfg.tunnels is not None:
            hops += (hop for hop in cfg.tunnels.ends if hop != cfg.tunnels.loopback)
        track = tuple(c.NhtOp(c.REGISTER_NHT, _track(hop)) for hop in hops)
        local = [self._local(ctx, port) for port in cfg.ports]
        if cfg.mesh:
            local.append(self._local(ctx, cfg.loopback))
        listen = tuple(c.SessionOp(c.LISTEN_OP, end) for end in local)
        return replace(output, sessions=listen + output.sessions, nht_ops=track)

    def on_run(self, ctx: c.AgentContext) -> c.AgentOutput:
        state: BgpState = ctx.agent_state
        inbox = tuple(
            entry
            for entry in ctx.inbox
            if isinstance(entry, (c.Delivery, c.SessionEvent))
        )
        for entry in ctx.inbox:
            if isinstance(entry, c.Rejection) and entry.reason == c.OVERFLOW:
                raise RuntimeError(
                    f'{ctx.device}: too many BGP messages wait on connection '
                    f'{entry.connection}'
                )
        if not ctx.config.enabled:
            if inbox:
                state = replace(state, held=state.held + inbox)
            return c.AgentOutput(state=state)
        return self._run(ctx, state, state.held + inbox)

    def _run(
        self,
        ctx: c.AgentContext,
        old: BgpState,
        inbox: tuple[c.Delivery | c.SessionEvent, ...],
    ) -> c.AgentOutput:
        sessions, leaving = _receive(old.sessions, inbox)
        sessions, lost = _interrupted(ctx, sessions)
        live = {i: view for i, view in ctx.connections.items() if view.state != c.DOWN}
        ended = (old.ended | lost) & live.keys() - leaving
        # Until its port is up again the peer cannot hear a Cease.
        ceasing = {
            i
            for i in ended
            if ctx.interfaces[live[i].local.scope or ''].oper == OperState.UP
        }
        leaving = (leaving | ceasing) & live.keys()
        best, rows = self._decide(ctx, sessions)
        sessions, updates = self._advertise(ctx, sessions, best)
        busy = [view for i, view in live.items() if i not in leaving | ended]
        state = BgpState(sessions, ended - ceasing)
        return c.AgentOutput(
            state=old if state == old else state,
            route_ops=(c.RouteOp(4, sync=rows),),
            messages=tuple(c.Message(i, Cease()) for i in sorted(ceasing)) + updates,
            sessions=tuple(
                c.SessionOp(c.LEAVE_OP, connection=i) for i in sorted(leaving)
            )
            + self._opening(ctx, busy),
        )

    # -- sessions ---------------------------------------------------------------

    def _local(self, ctx: c.AgentContext, peer: Peer) -> c.Endpoint:
        if isinstance(peer, str):
            port = ctx.interfaces[peer]
            if port.kind != IfKind.ETHERNET or port.link_local is None:
                raise ValueError(f'{peer}: an external session needs an Ethernet port')
            return c.Endpoint(6, port.link_local, _PORT, peer)
        return c.Endpoint(4, self.config.params.loopback, _PORT)

    def _opening(
        self, ctx: c.AgentContext, live: list[c.ConnectionView]
    ) -> tuple[c.SessionOp, ...]:
        """Open missing sessions on the active side."""
        cfg: BgpConfig = self.config.params
        busy = {
            view.local.scope or view.remote.address
            for view in live
            if view.remote is not None
        }
        remotes: dict[Peer, c.Endpoint] = {
            address: c.Endpoint(4, address, _PORT) for address in cfg.mesh
        }
        for near in ctx.neighbors:
            if near.scope and ctx.interfaces[near.scope].oper == OperState.UP:
                remotes[near.scope] = c.Endpoint(6, near.address, _PORT, near.scope)
        opening: list[c.SessionOp] = []
        for peer in cfg.peers:
            local, remote = self._local(ctx, peer), remotes.get(peer)
            if peer in busy or remote is None:
                continue
            active = (
                peer in cfg.active_ports
                if isinstance(peer, str) and cfg.active_ports is not None
                else local.address < remote.address
            )
            if active:
                # The arbitrary choice of active opener must not let iBGP
                # start before the other loopback has a return path.
                opening.append(
                    c.SessionOp(
                        c.OPEN_OP,
                        local,
                        remote,
                        timeout=None,
                        require_return_path=isinstance(peer, int),
                    )
                )
        return tuple(opening)

    # -- decision ---------------------------------------------------------------

    def _decide(
        self, ctx: c.AgentContext, sessions: PMap[Peer, Session]
    ) -> tuple[dict[Prefix, Path], tuple[Route, ...]]:
        """The path to advertise and the route to install for every prefix.

        RFC 4271 9.1.2.2: higher LOCAL_PREF, shorter AS_PATH, external before
        internal, nearer next hop.
        """
        cfg: BgpConfig = self.config.params
        own = self._own()
        found: dict[Prefix, list[tuple[tuple[Any, ...], Peer, Path]]] = {}
        for peer in cfg.peers:
            session = sessions.get(peer)
            if session is None:
                continue
            for prefix, path in session.learned.items():
                if prefix in own or cfg.asn in path.as_path:
                    continue
                cost = 0 if path.next_hop is None else _igp_cost(ctx, path.next_hop)
                if cost is not None:
                    rank = (
                        -path.local_pref,
                        len(path.as_path),
                        path.next_hop is not None,
                        cost,
                    )
                    found.setdefault(prefix, []).append((rank, peer, path))
        best: dict[Prefix, Path] = {}
        rows: list[Route] = []
        for prefix, paths in sorted(found.items()):
            first = min(paths, key=lambda item: (item[0], self._order(item[2])))
            best[prefix] = first[2]
            equal = [p for p in paths if p[0] == first[0]] if cfg.multipath else [first]
            hops = tuple(
                self._internal(path.next_hop)
                if path.next_hop is not None
                else Nexthop.via(str(peer), sessions[peer].address, 6)
                for _, peer, path in equal
            )
            external = best[prefix].next_hop is None
            distance = _EXTERNAL_DISTANCE if external else _INTERNAL_DISTANCE
            rows.append(Route(prefix, 4, _CLIENT, distance, hops))
        return best, tuple(rows)

    def _own(self) -> dict[Prefix, Path]:
        """What this router originates."""
        cfg: BgpConfig = self.config.params
        own = {(cfg.loopback, 32): Path()}
        if cfg.tunnels is not None and cfg.tunnels.local is not None:
            own[cfg.tunnels.local] = Path()
        return own

    def _internal(self, address: int) -> Nexthop:
        tunnels = self.config.params.tunnels
        if tunnels is None or address not in tunnels.ends:
            return Nexthop.recursive(address, 4)
        return Nexthop(policy=PolicyByClass(tunnels.ends[address], tunnels.colors))

    def _order(self, path: Path) -> tuple[Any, ...]:
        """Which of the equal paths is advertised: a drained router's comes last."""
        drain = self.config.params.drain_asn
        return drain in path.as_path, tuple((n == drain, n) for n in path.as_path)

    # -- advertisement ----------------------------------------------------------

    def _advertise(
        self,
        ctx: c.AgentContext,
        sessions: PMap[Peer, Session],
        best: dict[Prefix, Path],
    ) -> tuple[PMap[Peer, Session], tuple[c.Message, ...]]:
        """Send every peer what changed for it since the last UPDATE."""
        cfg: BgpConfig = self.config.params
        extra = ctx.config.as_path_prepend
        paths = {**self._own(), **best}
        tunnels = cfg.tunnels
        # What came from one internal peer does not go to another (RFC 4271 9.2).
        internal = PMap(
            (
                prefix,
                Path(
                    self._drained(path, extra),
                    path.local_pref,
                    cfg.loopback
                    if tunnels is None or prefix not in tunnels.prefixes
                    else tunnels.loopback,
                ),
            )
            for prefix, path in paths.items()
            if path.next_hop is None
        )
        messages: list[c.Message] = []
        for peer in cfg.peers:
            session = sessions.get(peer)
            if session is None:
                continue
            table = internal
            if isinstance(peer, str):
                again = extra + ctx.interfaces[peer].config.as_path_prepend
                number = (cfg.asn,) * (1 + again)
                table = PMap((k, Path(number + p.as_path)) for k, p in paths.items())
            withdrawn = tuple(prefix for prefix in session.sent if prefix not in table)
            routes = tuple(
                (prefix, path)
                for prefix, path in table.items()
                if session.sent.get(prefix) != path
            )
            if withdrawn or routes:
                update = Update(withdrawn, routes)
                messages.append(c.Message(session.connection, update))
                sessions = sessions.set(peer, replace(session, sent=table))
        return sessions, tuple(messages)

    def _drained(self, path: Path, extra: int) -> tuple[int, ...]:
        """Lengthen a path from outside the AS, not the router's own address."""
        lead = (self.config.params.drain_asn,) * extra if path.as_path else ()
        return lead + path.as_path


def _receive(
    sessions: PMap[Peer, Session], inbox: tuple[c.Delivery | c.SessionEvent, ...]
) -> tuple[PMap[Peer, Session], set[int]]:
    """Apply in order what arrived. Return also the connections the peer ended."""
    owners = {session.connection: peer for peer, session in sessions.items()}
    leaving: set[int] = set()
    for entry in inbox:
        connection = entry.connection
        assert connection is not None
        peer = owners.get(connection)
        if isinstance(entry, c.SessionEvent) and entry.state == c.ESTABLISHED:
            assert entry.local is not None and entry.remote is not None
            peer = entry.local.scope or entry.remote.address
            before = sessions.get(peer)
            if before is not None:  # its Cease is still on the way
                leaving.add(before.connection)
                del owners[before.connection]
            session = Session(connection, entry.remote.address, entry.time)
            sessions, owners[connection] = sessions.set(peer, session), peer
        elif isinstance(entry, c.SessionEvent) or isinstance(entry.payload, Cease):
            leaving.add(connection)
            if peer is not None:
                sessions = sessions.remove(peer)
                del owners[connection]
        elif peer is not None:
            session, update = sessions[peer], entry.payload
            learned = session.learned
            for prefix in update.withdrawn:
                learned = learned.remove(prefix)
            learned = learned.update(update.routes)
            sessions = sessions.set(peer, replace(session, learned=learned))
    return sessions, leaving


def _interrupted(
    ctx: c.AgentContext, sessions: PMap[Peer, Session]
) -> tuple[PMap[Peer, Session], set[int]]:
    """Drop the sessions whose port has gone down, even if it is up again."""
    lost: set[int] = set()
    for peer, session in sessions.items():
        if isinstance(peer, str):
            port = ctx.interfaces[peer]
            if port.oper != OperState.UP or (
                port.lost_since is not None and port.lost_since >= session.since
            ):
                sessions = sessions.remove(peer)
                lost.add(session.connection)
    return sessions, lost


def _igp_cost(ctx: c.AgentContext, address: int) -> int | None:
    """The IGP cost of a next hop, None if the IGP has no path to it.

    An address that only BGP can reach also counts as unreachable: its route
    would lean on itself (RFC 4271 9.1.2.1).
    """
    answer = ctx.nht.get(_track(address)) or ctx.resolve(_track(address))
    return answer.cost if answer.eligible else None


__all__ = ['BgpAgent', 'BgpConfig', 'BgpState', 'Cease', 'Path', 'Session', 'Update']
