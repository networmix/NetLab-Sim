"""Resolved routing-domain facts and the transit mask of each native flow."""

from __future__ import annotations

from collections.abc import Iterable

from netlab_sim._model.addressing import AddressFamily
from netlab_sim._model.state import NetworkState, PMap, record

Scope = tuple[str, ...]
"""Sorted barred routers. Flows with the same mask share the same tables."""

FlowEndpoints = tuple[str, int, int]
"""The original source router, address family and destination host."""


@record
class RoutingDomain:
    name: str
    nodes: Iterable[str]
    transit: bool = False
    spf_delay: float = 0.0

    def __post_init__(self) -> None:
        if isinstance(self.nodes, str):
            raise TypeError(
                'routing domain nodes must be an iterable of router names, not a string'
            )
        if not isinstance(self.transit, bool):
            raise TypeError('routing domain transit must be a bool')
        object.__setattr__(self, 'nodes', frozenset(self.nodes))
        if not (0 <= self.spf_delay < float('inf')):
            raise ValueError(
                f'routing domain {self.name!r}: invalid spf_delay {self.spf_delay!r}'
            )


def router_delays(domains: tuple[RoutingDomain, ...]) -> PMap[str, float]:
    """Assign one SPF delay per router and reject conflicting assignments."""
    names: set[str] = set()
    owners: dict[str, RoutingDomain] = {}
    for domain in sorted(domains, key=lambda d: d.name):
        if domain.name in names:
            raise ValueError(f'duplicate routing domain {domain.name!r}')
        names.add(domain.name)
        for node in sorted(domain.nodes):
            prior = owners.setdefault(node, domain)
            if prior.spf_delay != domain.spf_delay:
                raise ValueError(
                    f'router {node!r} has conflicting spf_delay in routing domains '
                    f'{prior.name!r} ({prior.spf_delay}) and {domain.name!r} ({domain.spf_delay})'
                )
    return PMap((name, domain.spf_delay) for name, domain in owners.items())


@record
class EndpointEligibility:
    """Immutable, factored table selector for one routing generation."""

    closed: frozenset[str]
    routers: PMap[str, frozenset[str]]
    hosts: PMap[tuple[int, int], frozenset[str]]

    def scope(self, endpoints: FlowEndpoints) -> Scope:
        if not self.closed:
            return ()
        source, af, dst = endpoints
        return tuple(
            sorted(
                self.closed.difference(
                    self.routers.get(source, ()), self.hosts.get((af, dst), ())
                )
            )
        )

    def scopes(self, names: Iterable[str]) -> list[Scope]:
        """All distinct restricted contexts, independent of offered traffic."""
        if not self.closed:
            return []
        # Pair effective membership signatures, not individual routers and hosts.
        sources = {self.routers.get(name, frozenset()) for name in names}
        destinations = set(self.hosts.values())
        # An address with no configured owner opens nothing.
        destinations.add(frozenset())
        masks = {
            self.closed - source - destination
            for source in sources
            for destination in destinations
        }
        return sorted(tuple(sorted(mask)) for mask in masks if mask)


def endpoint_eligibility(state: NetworkState) -> EndpointEligibility:
    """Routers opened by each endpoint, using config rather than oper state."""
    always_open: set[str] = set()
    restricted: list[frozenset[str]] = []
    for domain in state.routing_domains:
        if domain.transit:
            always_open.update(domain.nodes)
        else:
            restricted.append(frozenset(domain.nodes))
    closed: set[str] = set().union(*restricted) - always_open
    routers: dict[str, set[str]] = {}
    for members in restricted:
        opens = members & closed
        if opens:
            for name in members:
                routers.setdefault(name, set()).update(opens)

    hosts: dict[tuple[int, int], set[str]] = {}
    # A shared host address opens the domains of all its configured owners.
    for name, opens in routers.items():
        dev = state.devices.get(name)
        if dev is None:
            continue
        for port in dev.interfaces.values():
            for af, addresses in (
                (AddressFamily.IPV4, port.config.ipv4),
                (AddressFamily.IPV6, port.config.ipv6),
            ):
                for addr, _ in addresses:
                    hosts.setdefault((af, addr), set()).update(opens)
    return EndpointEligibility(
        frozenset(closed),
        PMap((name, frozenset(opens)) for name, opens in routers.items()),
        PMap((addr, frozenset(opens)) for addr, opens in hosts.items()),
    )
