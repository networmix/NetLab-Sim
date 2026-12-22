"""Installation deadlines for tables produced by different routing sources."""

import pytest

from netlab_sim._core import Environment
from netlab_sim._model import contracts as c
from netlab_sim._model.addressing import to_int
from netlab_sim._model.network import Network
from netlab_sim._model.routing import Nexthop, Route
from netlab_sim._runtime import Simulation
from netlab_sim._runtime.timeline import FibEvent
from tests.runtime.test_transport_integration import Plugin as QuietAgent


class LeafRoutes:
    client = c.ClientId('paths')
    profile = c.ClientProfile(client, 115)
    config = c.AgentConfig(run_delay=0)

    def subscriptions(self):
        return ()

    def table(self, ctx, *ports):
        address, af = to_int('10.0.0.4')
        route = Route(
            (address, 32),
            af,
            ctx.client,
            115,
            tuple(Nexthop(interface=port) for port in ports),
        )
        return c.RouteOp(af, sync=(route,))

    def on_init(self, ctx):
        return c.AgentOutput(
            route_ops=(self.table(ctx, 'p1', 'p2'),),
            timers=(c.TimerOp('new-table', 130),),
        )

    def on_run(self, ctx):
        if any(isinstance(entry, c.TimerFired) for entry in ctx.inbox):
            return c.AgentOutput(route_ops=(self.table(ctx, 'p2'),))
        return c.AgentOutput()


def test_port_failure_does_not_open_fib_window():
    net = Network()
    leaf2 = net.add_device('leaf2', fib_update_time=50, local_repair=False)
    spine1, spine2, leaf1 = [
        net.add_device(name) for name in ('spine1', 'spine2', 'leaf1')
    ]
    leaf1.add_loopback('lo', ipv4=['10.0.0.4/32'])
    for i, spine in enumerate((spine1, spine2), 1):
        link = net.add_p2p(leaf2, f'p{i}', spine, 'leaf2', unnumbered=True, speed=100)
        net.add_p2p(spine, 'leaf1', leaf1, f'p{i}', unnumbered=True, speed=100)
        spine.add_route('10.0.0.4/32', (Nexthop(interface='leaf1'),))
        if i == 1:
            cut = link
            leaf2.interface('p1').configure(carrier_delay_down=20)
    net.add_agent(leaf2, LeafRoutes())
    leaf2.add_route('198.51.100.0/24', (Nexthop(interface='p2'),))
    net.add_demand('d', 'leaf2', '10.0.0.4', 80)
    sim = Simulation(Environment(), net)
    sim.at(100, cut.fail)
    sim.at(140, lambda: leaf2.add_route('192.0.2.0/24', (Nexthop.blackhole(),)))
    sim.run_until(200)
    series = sim.timeline.delivered_series('d')
    loss = sum(
        (80 - delivered) * (right - max(left, 100))
        for (left, delivered), right in zip(
            series, [*(at for at, _ in series[1:]), 200], strict=True
        )
        if right > 100
    )
    # Forty units are lost from 100 to 130 + 50. The static route
    # published at 140 joins the agent's installation at 180.
    assert loss == 3200
    assert {
        (r.time, r.prefix, r.nexthops)
        for r in sim.timeline.select(kind=FibEvent, since=100)
        if r.device == 'leaf2'
    } == {
        (180, '10.0.0.4/32', ('p2',)),
        (180, '192.0.2.0/24', ()),
    }


@pytest.mark.parametrize('recursive', (None, 'agent', 'static'))
def test_static_and_agent_routes_share_port_detection_deadline(recursive):
    static_prefix = '10.0.0.5/32'
    agent_prefix = '10.0.0.4/32'
    update_prefix = '192.0.2.0/24'
    ports = (Nexthop(interface='p1'), Nexthop(interface='p2'))

    class MixedRoutes(LeafRoutes):
        def table(self, ctx, *selected):
            address, af = to_int('10.0.0.4')
            hops = (
                (Nexthop.recursive(*to_int('10.0.0.5')),)
                if recursive == 'agent'
                else ports
            )
            rows = (Route((address, 32), af, ctx.client, 115, hops),)
            if selected == ('p2',):
                # This prefix can only be installed after the agent publishes.
                update, _ = to_int('192.0.2.0')
                rows += (
                    Route((update, 24), af, ctx.client, 115, (Nexthop.blackhole(),)),
                )
            return c.RouteOp(af, sync=rows)

    net, a, cut = _two_paths('10.0.0.5')
    net.add_agent(a, MixedRoutes())
    a.add_route(
        static_prefix,
        (Nexthop.recursive(*to_int('10.0.0.4')),) if recursive == 'static' else ports,
    )
    sim = _run_failure(net, cut)
    assert _fib_events(sim) == {
        (170, static_prefix, ('p2',)),
        (170, agent_prefix, ('p2',)),
        (170, update_prefix, ()),
        (1050, static_prefix, ('p1', 'p2')),
        (1050, agent_prefix, ('p1', 'p2')),
    }


def test_static_ecmp_with_quiet_agent():
    net, a, cut = _two_paths('10.0.0.4')
    a.add_route('10.0.0.4/32', (Nexthop(interface='p1'), Nexthop(interface='p2')))
    net.add_agent(a, QuietAgent())
    sim = _run_failure(net, cut)
    series = sim.timeline.delivered_series('d')
    assert dict(series)[100] == 40
    assert (
        next(time for time, delivered in series if time > 100 and delivered == 80)
        == 170
    )
    assert _fib_events(sim) == {
        (170, '10.0.0.4/32', ('p2',)),
        (1050, '10.0.0.4/32', ('p1', 'p2')),
    }


def _two_paths(destination):
    net = Network()
    a = net.add_device('a', fib_update_time=50, local_repair=False)
    b = net.add_device('b')
    b.add_loopback('lo', ipv4=[f'{destination}/32'])
    cut = net.add_p2p(a, 'p1', b, 'p1', unnumbered=True, speed=100)
    net.add_p2p(a, 'p2', b, 'p2', unnumbered=True, speed=100)
    a.interface('p1').configure(carrier_delay_down=20)
    net.add_demand('d', 'a', destination, 80)
    return net, a, cut


def _run_failure(net, cut):
    sim = Simulation(Environment(), net)
    sim.at(100, cut.fail)
    sim.at(1000, cut.restore)
    sim.run_until(1200)
    return sim


def _fib_events(sim):
    return {
        (r.time, r.prefix, r.nexthops)
        for r in sim.timeline.select(kind=FibEvent, since=100)
        if r.device == 'a'
    }


def test_srv6_settings_share_the_first_deadline_with_an_agent_present():
    net = Network()
    edge = net.add_device('edge', fib_update_time=7)
    net.add_agent(edge, QuietAgent())
    sim = Simulation(Environment(), net)
    sim.at(20, lambda: edge.configure(srv6_source=333))
    sim.at(23, lambda: edge.configure(srv6_hop_limit=96))

    sim.run_until(26)
    for af in (4, 6):
        assert (
            edge.node.resolver_outcomes[af].processed_epoch
            < edge.node.resolver_input_epoch[af]
        )
    sim.run_until(27)
    for af in (4, 6):
        assert (
            edge.node.resolver_outcomes[af].processed_epoch
            == edge.node.resolver_input_epoch[af]
        )
    assert 'fib' in sim.timeline.stage_names(27)
