"""One Open/R area with static costs and IPv4 loopbacks.

Source references are to facebook/openr 81dae4ca2, under openr/.
The deterministic timing profile and its limits are in docs/reference.md.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field, replace
from fractions import Fraction
from math import isfinite

from netlab_sim._base.core import SimTime
from netlab_sim._model import contracts as c
from netlab_sim._model.interfaces import OperState
from netlab_sim._model.routing import Nexthop, Route
from netlab_sim._model.state import PMap, empty_pmap

_CLIENT = c.OPEN_R
_SPARK = 6666
_KV = 2018


class TimerError(ValueError):
    """Keep authored fields available when reporting an invalid override."""

    def __init__(self, message: str, *fields: str) -> None:
        super().__init__(message)
        self.fields = fields


@dataclass(frozen=True, slots=True)
class OpenRConfig:
    loopback: int
    ports: tuple[str, ...]
    # if/OpenrConfig.thrift:150-153,189-200,237-255,747
    spf_delay: SimTime = Fraction(1, 100)
    hold_time: SimTime = 30
    route_delete_delay: SimTime = 1
    linkflap_initial_backoff: SimTime = 60
    linkflap_max_backoff: SimTime = 300
    debounce_max: SimTime = Fraction(1, 4)
    hello_time: SimTime = 20
    # common/Constants.h:101-110
    link_down_delay: SimTime = Fraction(1, 1000)
    link_up_delay: SimTime = Fraction(1, 10)
    adjacency_delay: SimTime = 1
    fastinit_hello_time: SimTime = Fraction(1, 2)
    # A settled model starts its periodic checks at time zero.
    heartbeat_start: SimTime | None = None
    second_loopback: int | None = None

    def __post_init__(self) -> None:
        for name in (
            'spf_delay',
            'hold_time',
            'route_delete_delay',
            'linkflap_initial_backoff',
            'link_down_delay',
            'link_up_delay',
            'adjacency_delay',
            'fastinit_hello_time',
            'hello_time',
            'linkflap_max_backoff',
            'debounce_max',
        ):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or (isinstance(value, float) and not isfinite(value))
                or value < 0
            ):
                raise TimerError(f'{name} must be finite and nonnegative', name)
        if (
            not self.hello_time
            or not self.fastinit_hello_time
            or self.fastinit_hello_time > self.hello_time
        ):
            raise TimerError(
                'fastinit_hello_time must be positive and at most hello_time',
                'fastinit_hello_time',
                'hello_time',
            )
        if self.linkflap_initial_backoff > self.linkflap_max_backoff:
            raise TimerError(
                'linkflap_initial_backoff must be at most linkflap_max_backoff',
                'linkflap_initial_backoff',
                'linkflap_max_backoff',
            )
        if not self.hold_time:
            raise TimerError('hold_time must be positive', 'hold_time')
        if len(set(self.ports)) != len(self.ports):
            raise ValueError('duplicate Open/R port')
        if self.second_loopback is not None and (
            self.second_loopback == self.loopback
            or not 0 <= self.second_loopback < 2**32
        ):
            raise ValueError('Open/R needs a distinct second IPv4 loopback')


@dataclass(frozen=True, slots=True)
class Hello:
    origin: int
    port: str
    seen: int | None
    hold: SimTime


@dataclass(frozen=True, slots=True)
class Peer:
    origin: int
    port: str
    address: int
    hold: SimTime
    up: bool


@dataclass(frozen=True, slots=True, order=True)
class Edge:
    port: str
    peer: int
    remote: str
    metric: int


@dataclass(frozen=True, slots=True)
class Publication:
    origin: int
    version: tuple[int, int]
    edges: tuple[Edge, ...]
    second_loopback: int | None = None

    def newer_than(self, other: Publication) -> bool:
        """Whether this publication replaces *other* (KvStoreUtil.cpp:400-458).

        The generation and the sequence number form the version. A tie is
        decided by comparing the fields in order, since this profile has no
        wire encoding. Each key has one origin, and there are no TTL updates.
        """
        if self is other:
            return False
        return (
            self.version,
            self.origin,
            self.edges,
            -1 if self.second_loopback is None else self.second_loopback,
        ) > (
            other.version,
            other.origin,
            other.edges,
            -1 if other.second_loopback is None else other.second_loopback,
        )


@dataclass(frozen=True, slots=True)
class Port:
    discovery_start: SimTime | None = None
    peer: Peer | None = None
    up: bool = False
    observed_loss: SimTime | None = None
    last_flap: SimTime | None = None
    penalty: SimTime = 0


@dataclass(frozen=True, slots=True)
class OpenRState:
    ports: PMap[str, Port] = field(default_factory=empty_pmap)
    sessions: PMap[str, int] = field(default_factory=empty_pmap)
    database: PMap[int, Publication] = field(default_factory=empty_pmap)
    rows: tuple[Route, ...] = ()
    debounce: SimTime = 0
    pending: bool = False
    held: tuple[c.InboxEntry, ...] = ()


def _reverse(node: int, edge: Edge, back: Edge) -> bool:
    return back.port == edge.remote and back.peer == node and back.remote == edge.port


def _topology_changed(
    before: PMap[int, Publication], after: PMap[int, Publication], changed: set[int]
) -> bool:
    """Whether the changed publications alter a link or a second loopback
    (Decision.cpp:37-49, LinkState.cpp:316-390). After one end has withdrawn a
    link, the withdrawal of the other end changes nothing.
    """
    for node in changed:
        prior = before.get(node)
        if prior and prior.second_loopback != after[node].second_loopback:
            return True
        old = set(prior.edges) if prior else set()
        new = set(after[node].edges)
        for edge in old ^ new:
            peer = (before if edge in old else after).get(edge.peer)
            if peer and any(_reverse(node, edge, back) for back in peer.edges):
                return True
    return False


def adjacencies(
    database: PMap[int, Publication],
) -> dict[int, list[tuple[Edge, int]]]:
    """The directions and costs visible in one router's published database."""
    edges = {(node, e.port): e for node, pub in database.items() for e in pub.edges}
    graph: dict[int, list[tuple[Edge, int]]] = {}
    for node, pub in database.items():
        graph[node] = []
        for edge in pub.edges:
            back = edges.get((edge.peer, edge.remote))
            if back is not None and _reverse(node, edge, back):
                graph[node].append((edge, max(edge.metric, back.metric)))
    return graph


def routes(source: int, database: PMap[int, Publication]) -> tuple[Route, ...]:
    """Shortest paths with all equal-cost first hops, as Decision computes them
    (decision/LinkState.cpp:216-223,628-652 and Link.cpp:141-142).
    """
    graph = adjacencies(database)
    distances = {source: 0}
    hops: dict[int, set[str]] = {source: set()}
    heap = [(0, source)]
    while heap:
        cost, node = heapq.heappop(heap)
        if cost != distances[node]:
            continue
        for edge, metric in graph[node]:
            distance = cost + metric
            # Strictly positive costs settle all equal predecessors first.
            first = {edge.port} if node == source else hops[node]
            if edge.peer not in distances or distance < distances[edge.peer]:
                distances[edge.peer] = distance
                hops[edge.peer] = first.copy()
                heapq.heappush(heap, (distance, edge.peer))
            elif distance == distances[edge.peer]:
                hops[edge.peer].update(first)
    return tuple(
        Route(
            (address, 32),
            4,
            _CLIENT,
            10,
            tuple(Nexthop.via(port) for port in sorted(hops[node])),
            distances[node],
        )
        for node in sorted(hops)
        if node != source
        for address in (node, database[node].second_loopback)
        if address is not None
    )


def _publish(
    old: tuple[Route, ...],
    new: tuple[Route, ...],
    delay: SimTime,
    armed: PMap[str, SimTime],
    fired: set[str],
    timers: dict[str, SimTime | None],
) -> tuple[Route, ...]:
    """The rows to publish, where an unreachable route is kept until its
    deletion timer fires (Fib.cpp:413-427,568-579). A replacement cancels the
    timer.
    """
    wanted = {r.prefix[0]: r for r in new}
    for row in old:
        origin = row.prefix[0]
        key = f'delete:{origin}'
        if origin in wanted:
            if key in armed:
                timers[key] = None
        elif delay and key not in fired:
            wanted[origin] = row
            if key not in armed:
                timers[key] = delay
    return tuple(wanted[node] for node in sorted(wanted))


@dataclass(frozen=True, slots=True, init=False)
class OpenRAgent:
    config: c.AgentConfig
    client: c.ClientId
    profile: c.ClientProfile

    def __init__(self, config: OpenRConfig) -> None:
        object.__setattr__(self, 'client', _CLIENT)
        object.__setattr__(
            self, 'profile', c.ClientProfile(_CLIENT, 10, link_state=True)
        )
        object.__setattr__(
            self,
            'config',
            c.AgentConfig(
                run_delay=0,
                processing_delay=0,
                listen_ports=(_SPARK,),
                route_results=False,
                params=config,
            ),
        )

    def subscriptions(self) -> tuple[c.Path, ...]:
        return (('config', 'enabled_since'),) + tuple(
            ('interfaces', port) for port in self.config.params.ports
        )

    def on_init(self, ctx: c.AgentContext) -> c.AgentOutput:
        return self._run(ctx, OpenRState(), True)

    def on_run(self, ctx: c.AgentContext) -> c.AgentOutput:
        if not ctx.config.enabled:
            state: OpenRState = ctx.agent_state
            if ctx.inbox:
                state = replace(state, held=state.held + ctx.inbox)
            return c.AgentOutput(state=state)
        return self._run(ctx, ctx.agent_state, False)

    def _run(
        self, ctx: c.AgentContext, old: OpenRState, initial: bool
    ) -> c.AgentOutput:
        cfg: OpenRConfig = self.config.params
        inbox = old.held + ctx.inbox
        fired = {x.name for x in inbox if isinstance(x, c.TimerFired)}
        timers: dict[str, SimTime | None] = {}
        packets: list[c.Datagram] = []
        sessions: list[c.SessionOp] = []
        hellos: dict[str, list[tuple[Hello, int]]] = {}
        for entry in inbox:
            if isinstance(entry, c.Rejection) and entry.reason in (
                c.OVERFLOW,
                'INBOX_FULL',
            ):
                raise RuntimeError(f'{ctx.device}: Open/R inbox or send queue overflow')
            if (
                isinstance(entry, c.Delivery)
                and isinstance(entry.payload, Hello)
                and entry.sender
                and entry.port == _SPARK
                and entry.interface
            ):
                hellos.setdefault(entry.interface, []).append(
                    (entry.payload, entry.sender.endpoint.address)
                )
        ports: dict[str, Port] = {}
        connected: dict[str, Peer] = {}
        pending = False
        lost_neighbour = False
        for name in cfg.ports:
            iface = ctx.interfaces[name]
            if (
                iface.link_local is None
                or not iface.unnumbered
                or not iface.config.igp
                or iface.metric <= 0
            ):
                raise ValueError(
                    f'{name}: Open/R needs an unnumbered IGP port with positive metric'
                )
            if initial:
                sessions.append(
                    c.SessionOp(c.LISTEN_OP, c.Endpoint(6, iface.link_local, _KV, name))
                )
            prior = old.ports.get(name, Port())
            port = _spark(
                cfg,
                ctx.now,
                iface,
                prior,
                hellos.get(name, []),
                fired,
                ctx.timers,
                timers,
                packets,
            )
            ports[name] = port
            if prior.peer and prior.peer.up and prior.peer != port.peer:
                lost_neighbour = True
            if port.peer and port.peer.up:
                connected[name] = port.peer
            elif iface.oper == OperState.UP:
                pending = True
        chosen = _connect(ctx, connected, sessions)
        pending |= len(chosen) < len({p.origin for p in connected.values()})
        edges = tuple(
            Edge(name, peer.origin, peer.port, ctx.interfaces[name].metric)
            for name, peer in sorted(connected.items())
        )
        previous = old.database.get(cfg.loopback)
        advertised = previous.edges if previous else ()
        # LinkMonitor.cpp:541-542,623-636,840-850,1735,1787-1793,2139-2143.
        # Losing even an unpublished neighbour flushes the current state.
        # Metric edits share the first deadline even if the metric reverts
        # (AsyncThrottle.cpp:25-27).
        if lost_neighbour:
            if 'adj' in ctx.timers:
                timers['adj'] = None
        elif edges != advertised and cfg.adjacency_delay and 'adj' not in fired:
            if 'adj' not in ctx.timers:
                timers['adj'] = cfg.adjacency_delay
            edges = advertised

        db = old.database
        if previous is None or edges != advertised:
            seq = 1 if previous is None else previous.version[1] + 1
            db = db.set(
                cfg.loopback,
                Publication(
                    cfg.loopback, (ctx.generation, seq), edges, cfg.second_loopback
                ),
            )
        db, messages, changed = _flood(ctx, cfg.loopback, db, old, chosen)
        rows = old.rows
        wait = old.debounce
        # Decision.cpp:207-211, common/AsyncDebounce.h:45-51,67-70
        compute = 'spf' in fired
        if (
            changed
            and not compute
            and (wait or _topology_changed(old.database, db, changed))
        ):
            maximum = max(cfg.spf_delay, cfg.debounce_max)
            if not cfg.spf_delay:
                compute = True
            elif wait < maximum:
                wait = min(maximum, 2 * wait if wait else cfg.spf_delay)
                timers['spf'] = wait
        if compute:
            ctx.stats.add('spf')
            wait = 0
            rows = _publish(
                rows,
                routes(cfg.loopback, db),
                cfg.route_delete_delay,
                ctx.timers,
                fired,
                timers,
            )
        else:
            rows = tuple(r for r in rows if f'delete:{r.prefix[0]}' not in fired)
        armed = (set(ctx.timers) - timers.keys()) | {
            k for k, v in timers.items() if v is not None
        }
        pending |= any(not k.startswith(('hold:', 'beat:')) for k in armed)
        state = OpenRState(PMap(ports), PMap(chosen), db, rows, wait, pending)
        return c.AgentOutput(
            state=old if state == old else state,
            table_pending=bool(wait) or any(k.startswith('down:') for k in armed),
            sessions=tuple(sessions),
            messages=messages,
            datagrams=tuple(packets),
            timers=tuple(c.TimerOp(k, v) for k, v in sorted(timers.items())),
            route_ops=(c.RouteOp(4, sync=rows),) if initial or rows != old.rows else (),
        )


def _spark(
    cfg: OpenRConfig,
    now: SimTime,
    iface: c.InterfaceView,
    prior: Port,
    received: list[tuple[Hello, int]],
    fired: set[str],
    armed: PMap[str, SimTime],
    timers: dict[str, SimTime | None],
    packets: list[c.Datagram],
) -> Port:
    """Run neighbour discovery on one port.

    A neighbour is up once each end sees its own identity in a hello of the
    other, and then while heartbeats arrive
    (Spark.cpp:1314-1318,1432-1455,1622-1633,2065-2069,2388-2406). The link
    penalty starts when the port goes down, not when it returns
    (InterfaceEntry.cpp:48-77).
    """
    name = iface.name
    hello, beat, hold, down = (
        f'{key}:{name}' for key in ('hello', 'beat', 'hold', 'down')
    )
    # Enabling a router can refresh lost_since on an already down port.
    # Remember that observation separately from the last penalized flap.
    up = iface.oper == OperState.UP
    lost = iface.lost_since
    flap = prior.up and lost != prior.observed_loss
    port = prior
    if up != prior.up or lost != prior.observed_loss:
        port = replace(prior, up=up, observed_loss=lost)
    if flap and lost is not None:
        penalty = cfg.linkflap_initial_backoff
        if (
            prior.last_flap is not None
            and lost - prior.last_flap <= cfg.linkflap_max_backoff
        ):
            penalty = min(cfg.linkflap_max_backoff, prior.penalty * 2)
        port = replace(port, last_flap=lost, penalty=penalty)
        if cfg.link_down_delay:
            timers[down] = cfg.link_down_delay
            return port
    if down in armed:
        return port
    if down in fired or (flap and not cfg.link_down_delay):
        port = replace(port, discovery_start=None, peer=None)
        for key in (hold, beat, hello):
            timers[key] = None
    if not up:
        return port
    send = hello in fired or beat in fired
    if port.discovery_start is None:
        if hello in armed and hello not in timers:
            return port
        ready = now + cfg.link_up_delay if hello not in fired else now
        if port.last_flap is not None:
            ready = max(ready, port.last_flap + port.penalty)
        if hello not in fired:
            ready += cfg.fastinit_hello_time
        if ready > now:
            timers[hello] = ready - now
            return port
        send = True
        port = replace(port, discovery_start=now - cfg.fastinit_hello_time)
    peer = port.peer
    if hold in fired:
        peer = None
        send = True
        timers[beat] = None
    start = max(0, cfg.heartbeat_start - now) if cfg.heartbeat_start is not None else 0
    for msg, address in received:
        if msg.origin == cfg.loopback:
            continue
        candidate = Peer(
            msg.origin,
            msg.port,
            address,
            min(cfg.hold_time, msg.hold),
            msg.seen == cfg.loopback,
        )
        if candidate != peer or not candidate.up:
            send = True
        peer = candidate
        if peer.up:
            timers[hold] = start + peer.hold
            timers[hello] = None
    if send:
        packets.append(
            c.Datagram(
                name,
                Hello(cfg.loopback, name, peer.origin if peer else None, cfg.hold_time),
                _SPARK,
                link_local=True,
            )
        )
        if peer and peer.up:
            timers[beat] = start + peer.hold * Fraction(1, 3)
        else:
            assert port.discovery_start is not None
            timers[hello] = (
                cfg.fastinit_hello_time
                if now - port.discovery_start <= 6 * cfg.fastinit_hello_time
                else cfg.hello_time
            )
    return replace(port, peer=peer)


def _connect(
    ctx: c.AgentContext,
    peers: dict[str, Peer],
    ops: list[c.SessionOp],
) -> dict[str, int]:
    """Each peer keeps its own first live Spark adjacency for its client.

    LinkMonitor.cpp:712-835 and KvStore-inl.h:3048-3101. Only loss of the
    selected adjacency moves the client. A remote client can use another
    interface, even before local detection catches up.
    """
    chosen: dict[str, int] = {}
    busy: set[int] = set()
    for i, view in ctx.connections.sorted_items():
        if not view.initiator or view.state not in (c.CONNECTING, c.ESTABLISHED):
            continue
        port = view.local.scope or ''
        peer = peers.get(port)
        if not peer or not view.remote or view.remote.address != peer.address:
            ops.append(c.SessionOp(c.ABORT_OP, connection=i))
            continue
        busy.add(peer.origin)
        if view.state == c.ESTABLISHED:
            chosen[port] = i
    for port, peer in sorted(peers.items()):
        if peer.origin not in busy:
            ops.append(
                c.SessionOp(
                    c.OPEN_OP,
                    c.Endpoint(6, ctx.interfaces[port].link_local or 0, _KV, port),
                    c.Endpoint(6, peer.address, _KV, port),
                    timeout=None,
                )
            )
            busy.add(peer.origin)
    return chosen


def _flood(
    ctx: c.AgentContext,
    source: int,
    db: PMap[int, Publication],
    old: OpenRState,
    chosen: dict[str, int],
) -> tuple[PMap[int, Publication], tuple[c.Message, ...], set[int]]:
    """Merge the publications received and send on what is new.

    Only the origin writes its key, and after a restart it does so with a new
    generation. The full exchange on each new session makes up for publications
    that were missed (KvStoreUtil.cpp:344-584 and
    KvStore-inl.h:3544-3550,3666-3672,4494).
    """
    changes: dict[int, int | None] = {}
    if db is not old.database:
        changes[source] = None
    replies = []
    for item in old.held + ctx.inbox:
        if (
            not isinstance(item, (c.Delivery, c.SessionEvent))
            or item.connection is None
        ):
            continue
        view = ctx.connections.get(item.connection)
        if view is None or view.state != c.ESTABLISHED:
            continue
        port = view.local.scope or ''
        if isinstance(item, c.SessionEvent):
            if not view.initiator and item.state == c.ESTABLISHED:
                replies.append(item.connection)
            continue
        if view.initiator and chosen.get(port) != item.connection:
            continue
        for pub in item.payload:
            if pub.origin == source:
                continue
            existing = db.get(pub.origin)
            if existing is None or pub.newer_than(existing):
                db = db.set(pub.origin, pub)
                changes[pub.origin] = chosen.get(port)
    full = ()
    if replies or any(old.sessions.get(p) != i for p, i in chosen.items()):
        full = tuple(p for _, p in db.sorted_items())
    messages = [c.Message(i, full) for i in replies]
    for port, i in sorted(chosen.items()):
        if old.sessions.get(port) != i:
            batch = full
        else:
            batch = tuple(db[n] for n in sorted(changes) if changes[n] != i)
        if batch:
            messages.append(c.Message(i, batch))
    return db, tuple(messages), set(changes)
