"""A BGP speaker for one router (RFC 4271, RFC 7938).

Register ``net.add_agent(device, BgpAgent(BgpConfig(asn, loopback, ...)))`` on
every router that speaks BGP. A session runs over each port in ``ports`` to the
speaker at its other end (eBGP, on IPv6 link-local addresses), and from the
loopback to each loopback in ``mesh`` (iBGP). The end with the lower address
opens it. Every router advertises its own loopback, and accepts and passes on
all the paths it hears: there is no routing policy.

A session on a port ends as soon as the router notices that the port went
down. If the port is up again by the time the router acts on it, the peer gets
a Cease and the session starts anew with the whole table. Otherwise the peer
learns of the failure from its own port. Internal sessions have no hold timer.
They wait for a path between the loopbacks, and a next hop that the IGP cannot
reach takes its paths out of the decision. There is no advertisement interval,
so an UPDATE leaves with the decision that caused it.

A drained router keeps its own choice and makes its paths longer for others.
``as_path_prepend`` in the device configuration repeats its AS number to
external peers and puts ``drain_asn`` as many times into the external paths it
sends to internal ones. ``as_path_prepend`` of a port repeats the AS number on
that port only.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from netlab_sim._core import SimTime
from netlab_sim._model import contracts as c
from netlab_sim._model.interfaces import OperState
from netlab_sim._model.routing import Nexthop, Route
from netlab_sim._model.state import PMap, empty_pmap

_CLIENT = c.ClientId('bgp', 0)
_PORT = 179
_MAX_ASN = (1 << 32) - 1
_EXTERNAL_DISTANCE, _INTERNAL_DISTANCE = 20, 200
_NO_TIMEOUT = 10**9
"""Seconds a session waits for a path to its peer."""

Prefix = tuple[int, int]
Peer = str | int
"""The local port of an external peer or the loopback of an internal one."""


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
    """The last message of a session whose port went down and came back."""


@dataclass(frozen=True, slots=True)
class Session:
    connection: int
    address: int
    """The peer's address."""
    port_since: SimTime | None
    """When the port came up, None for an internal session."""
    learned: PMap[Prefix, Path] = field(default_factory=empty_pmap)
    sent: PMap[Prefix, Path] = field(default_factory=empty_pmap)


@dataclass(frozen=True, slots=True)
class BgpState:
    sessions: PMap[Peer, Session] = field(default_factory=empty_pmap)
    ended: PMap[int, bool] = field(default_factory=empty_pmap)
    """Connections given up when their port went down, and whether a Cease was sent."""
    held: tuple[c.Delivery, ...] = ()
    """Messages the router had not handled when it went off."""


def _track(address: int) -> c.NhtKey:
    return c.NhtKey(_CLIENT, 4, address)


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
        paths: list[c.Path] = [
            ('config', 'enabled'),
            ('config', 'as_path_prepend'),
            ('neighbors',),
        ]
        for port in self.config.params.ports:
            paths.append(('interfaces', port, 'oper', 'oper'))
            paths.append(('interfaces', port, 'config', 'as_path_prepend'))
        return tuple(paths)

    def on_init(self, ctx: c.AgentContext) -> c.AgentOutput:
        cfg: BgpConfig = self.config.params
        output = self._run(ctx, BgpState(), ())
        local = [self._local(ctx, port) for port in cfg.ports]
        if cfg.mesh:
            local.append(self._local(ctx, cfg.loopback))
        listen = tuple(c.SessionOp(c.LISTEN_OP, end) for end in local)
        return replace(output, sessions=listen + output.sessions)

    def on_run(self, ctx: c.AgentContext) -> c.AgentOutput:
        state: BgpState = ctx.agent_state
        inbox = tuple(e for e in ctx.inbox if isinstance(e, c.Delivery))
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
        self, ctx: c.AgentContext, old: BgpState, inbox: tuple[c.Delivery, ...]
    ) -> c.AgentOutput:
        current, ended, closing = self._connections(ctx, old)
        sessions, opening = self._sessions(ctx, old.sessions, current)
        sessions = _receive(sessions, inbox)
        hops = {
            path.next_hop
            for session in sessions.values()
            for path in session.learned.values()
            if path.next_hop is not None
        }
        tracked = {key.address for key in ctx.nht}
        best, rows = self._decide(ctx, sessions)
        sessions, updates = self._advertise(ctx, sessions, best)
        state = BgpState(sessions, ended)
        return c.AgentOutput(
            state=old if state == old else state,
            route_ops=(c.RouteOp(4, sync=rows),),
            nht_ops=tuple(
                c.NhtOp(kind, _track(address))
                for kind, addresses in (
                    (c.REGISTER_NHT, hops - tracked),
                    (c.UNREGISTER_NHT, tracked - hops),
                )
                for address in sorted(addresses)
            ),
            # A closed connection first delivers what it holds, here the Cease.
            messages=tuple(c.Message(i, Cease()) for i in closing) + updates,
            sessions=tuple(c.SessionOp(c.CLOSE_OP, connection=i) for i in closing)
            + opening,
        )

    # -- sessions ---------------------------------------------------------------

    def _local(self, ctx: c.AgentContext, peer: Peer) -> c.Endpoint:
        if isinstance(peer, str):
            address = ctx.interfaces[peer].link_local
            assert address is not None, 'an external session needs an Ethernet port'
            return c.Endpoint(6, address, _PORT, peer)
        return c.Endpoint(4, self.config.params.loopback, _PORT)

    def _connections(
        self, ctx: c.AgentContext, old: BgpState
    ) -> tuple[dict[Peer, c.ConnectionView], PMap[int, bool], tuple[int, ...]]:
        """The connection to use for every peer, those given up and those to close."""
        current: dict[Peer, c.ConnectionView] = {}
        ended: dict[int, bool] = {}
        closing: list[int] = []
        for view in ctx.connections.values():  # oldest first, so the newest is used
            if view.state == c.DOWN:
                continue
            assert view.remote is not None
            peer = view.local.scope or view.remote.address
            if isinstance(peer, str) and view.state == c.ESTABLISHED:
                up = ctx.interfaces[peer].oper == OperState.UP
                if not up or view.id in old.ended or _interrupted(ctx, old, peer, view):
                    told = old.ended.get(view.id, False)
                    if up and not told:
                        closing.append(view.id)
                    ended[view.id] = up or told
                    continue
            current[peer] = view
        return current, PMap(ended), tuple(closing)

    def _sessions(
        self,
        ctx: c.AgentContext,
        sessions: PMap[Peer, Session],
        current: dict[Peer, c.ConnectionView],
    ) -> tuple[PMap[Peer, Session], tuple[c.SessionOp, ...]]:
        """Drop the sessions that lost their connection, start and open new ones."""
        cfg: BgpConfig = self.config.params
        remotes: dict[Peer, c.Endpoint] = {
            address: c.Endpoint(4, address, _PORT) for address in cfg.mesh
        }
        for near in ctx.neighbors:
            if near.scope and ctx.interfaces[near.scope].oper == OperState.UP:
                remotes[near.scope] = c.Endpoint(6, near.address, _PORT, near.scope)
        opening: list[c.SessionOp] = []
        for peer in cfg.peers:
            view, session = current.get(peer), sessions.get(peer)
            if session is not None and (view is None or view.id != session.connection):
                sessions, session = sessions.remove(peer), None
            if view is None:
                local, remote = self._local(ctx, peer), remotes.get(peer)
                if remote is not None and local.address < remote.address:
                    opening.append(
                        c.SessionOp(c.OPEN_OP, local, remote, timeout=_NO_TIMEOUT)
                    )
            elif session is None and view.state == c.ESTABLISHED:
                assert view.remote is not None
                since = ctx.interfaces[peer].since if isinstance(peer, str) else None
                session = Session(view.id, view.remote.address, since)
                sessions = sessions.set(peer, session)
        return sessions, tuple(opening)

    # -- decision ---------------------------------------------------------------

    def _decide(
        self, ctx: c.AgentContext, sessions: PMap[Peer, Session]
    ) -> tuple[dict[Prefix, Path], tuple[Route, ...]]:
        """The path to advertise and the route to install for every prefix.

        RFC 4271 9.1.2.2: higher LOCAL_PREF, shorter AS_PATH, external before
        internal, nearer next hop.
        """
        cfg: BgpConfig = self.config.params
        found: dict[Prefix, list[tuple[tuple[Any, ...], Peer, Path]]] = {}
        for peer in cfg.peers:
            session = sessions.get(peer)
            if session is None:
                continue
            for prefix, path in session.learned.items():
                if prefix == (cfg.loopback, 32) or cfg.asn in path.as_path:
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
                Nexthop.recursive(path.next_hop, 4)
                if path.next_hop is not None
                else Nexthop.via(str(peer), sessions[peer].address, 6)
                for _, peer, path in equal
            )
            external = best[prefix].next_hop is None
            distance = _EXTERNAL_DISTANCE if external else _INTERNAL_DISTANCE
            rows.append(Route(prefix, 4, _CLIENT, distance, hops))
        return best, tuple(rows)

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
        paths = {(cfg.loopback, 32): Path(), **best}
        # What came from one internal peer does not go to another (RFC 4271 9.2).
        internal = PMap(
            (prefix, Path(self._drained(path, extra), path.local_pref, cfg.loopback))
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


def _interrupted(
    ctx: c.AgentContext, old: BgpState, port: str, view: c.ConnectionView
) -> bool:
    """Whether the port went down and came back since the session began.

    A router that was off for a moment also finds its ports restarted. Its
    peers did not notice, so its sessions live on.
    """
    session = old.sessions.get(port)
    return (
        session is not None
        and session.connection == view.id
        and ctx.interfaces[port].since
        not in (session.port_since, ctx.config.enabled_since)
    )


def _receive(
    sessions: PMap[Peer, Session], inbox: tuple[c.Delivery, ...]
) -> PMap[Peer, Session]:
    owners = {session.connection: peer for peer, session in sessions.items()}
    for entry in inbox:
        peer = owners.get(entry.connection or 0)
        if peer is None or not isinstance(entry.payload, Update):
            continue
        session = sessions[peer]
        learned = session.learned
        for prefix in entry.payload.withdrawn:
            learned = learned.remove(prefix)
        learned = learned.update(entry.payload.routes)
        sessions = sessions.set(peer, replace(session, learned=learned))
    return sessions


def _igp_cost(ctx: c.AgentContext, address: int) -> int | None:
    """The IGP cost of a next hop, None if the IGP has no path to it.

    An address that only BGP can reach also counts as unreachable: its route
    would lean on itself (RFC 4271 9.1.2.1).
    """
    answer = ctx.nht.get(_track(address)) or ctx.resolve(_track(address))
    return answer.cost if answer.eligible else None


__all__ = ['BgpAgent', 'BgpConfig', 'BgpState', 'Cease', 'Path', 'Session', 'Update']
