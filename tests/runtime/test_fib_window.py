"""Installation deadlines for tables produced by different routing sources."""

from dataclasses import replace

import pytest

from netlab_sim._base.core import Environment
from netlab_sim._model import contracts as c
from netlab_sim._model.addressing import to_int
from netlab_sim._model.igp import oracle_igp
from netlab_sim._model.interfaces import OperState
from netlab_sim._model.network import Network
from netlab_sim._model.routing import Nexthop, Route
from netlab_sim._runtime import Simulation
from netlab_sim._runtime.timeline import FibEvent
from tests.agents.fixtures import topology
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


class PortRoutes(LeafRoutes):
    config = c.AgentConfig(run_delay=10)

    def subscriptions(self):
        return (('interfaces', 'p1', 'oper'),)

    def on_init(self, ctx):
        return c.AgentOutput(route_ops=(self.table(ctx, 'p1', 'p2'),))

    def on_run(self, ctx):
        ports = tuple(p for p in ('p1', 'p2') if ctx.interfaces[p].oper == OperState.UP)
        return c.AgentOutput(route_ops=(self.table(ctx, *ports),))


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
    net.add_agent(leaf2, PortRoutes())
    leaf2.add_route('198.51.100.0/24', (Nexthop(interface='p2'),))
    net.add_demand('d', 'leaf2', '10.0.0.4', 80)
    sim = Simulation(Environment(), net)
    sim.at(100, cut.fail)
    sim.at(140, lambda: leaf2.add_route('192.0.2.0/24', (Nexthop.blackhole(),)))
    sim.run_until(200)
    # Forty units are lost from 100 to 130 + 50. The static route
    # published at 140 joins the agent's installation at 180.
    assert _loss(sim, 200) == 3200
    assert {
        (r.time, r.prefix, r.nexthops)
        for r in sim.timeline.select(kind=FibEvent, since=100)
        if r.device == 'leaf2'
    } == {
        (180, '10.0.0.4/32', ('p2',)),
        (180, '192.0.2.0/24', ()),
    }


@pytest.mark.parametrize(
    ('case', 'deadline', 'loss'),
    [
        ('unsubscribed', 170, 2800),
        ('unchanged', 180, 3200),
        ('removed', 175, 3000),
        ('datagram', 180, 3200),
    ],
)
def test_fib_window_when_agent_keeps_routes(case, deadline, loss):
    class KeepsRoutes(PortRoutes):
        config = c.AgentConfig(run_delay=10, route_results=False, listen_ports=(179,))

        def subscriptions(self):
            return () if case == 'unsubscribed' else super().subscriptions()

        def on_run(self, ctx):
            return c.AgentOutput(state=ctx.inbox)

    net, a, cut = _two_paths('10.0.0.4')
    net.add_agent(a, KeepsRoutes())
    if case == 'datagram':
        peer = next(link for link in net.links.values() if link.id != cut.id)
        peer.configure(delay=1)
        send = c.AgentOutput(datagrams=(c.Datagram('p2', 'hello', port=179),))
        net.add_agent(
            'b',
            QuietAgent(
                initial=c.AgentOutput(timers=(c.TimerOp('send', 124),)),
                actions=(('send', send),),
            ),
        )
    sim = Simulation(Environment(), net)
    sim.at(100, cut.fail)
    if case == 'removed':
        sim.at(125, lambda: net.remove_agent(a, 'paths'))
    sim.run_until(124)
    runs_before_delivery = a.node.agents['paths'].runs
    sim.run_until(2000)
    assert _loss(sim, 2000) == loss
    assert _fib_events(sim) == {(deadline, '10.0.0.4/32', ('p2',))}
    if case == 'datagram':
        node = a.node.agents['paths']
        (message,) = node.state
        assert isinstance(message, c.Delivery)
        assert (message.time, message.payload) == (125, 'hello')
        assert node.receipt.time == 130
        assert node.runs == runs_before_delivery + 1


def test_later_agent_runs_do_not_extend_fib_wait():
    class Busy(PortRoutes):
        def __init__(self, name):
            self.client = c.ClientId(name)
            self.profile = c.ClientProfile(self.client, 115)

        def on_init(self, ctx):
            return super().on_init(ctx) if ctx.client.name == 'x' else c.AgentOutput()

        def on_run(self, ctx):
            return c.AgentOutput()

    net, a, cut = _two_paths('10.0.0.4')
    for name in ('x', 'y'):
        net.add_agent(a, Busy(name))
    sim = Simulation(Environment(), net)
    sim.at(100, cut.fail)

    def message(name):
        generation = sim.agents.generation('a', name)
        entry = c.TimerFired(sim.env.now, 'message', generation)
        sim.agents.deliver('a', name, entry)

    # One of the two agents always has a run scheduled.
    for offset, name in enumerate(('x', 'y')):
        for at in range(90 + 6 * offset, 1000, 12):
            sim.at(at, lambda name=name: message(name))
    sim.run_until(1000)
    assert _fib_events(sim) == {(180, '10.0.0.4/32', ('p2',))}
    assert _loss(sim, 1000) == 3200


@pytest.mark.parametrize('remote_failure', [False, True])
def test_unchanged_igp_table_does_not_open_fib_window(remote_failure):
    net, a, cut = _two_paths('10.0.0.4')
    for dev in (a, net.device('b')):
        for port in ('p1', 'p2'):
            dev.interface(port).configure(igp=False)
    x, y = net.add_device('x'), net.add_device('y')
    x.add_loopback('lo', ipv4=['10.0.1.1/32'])
    y.add_loopback('lo', ipv4=['10.0.1.2/32'])
    net.add_p2p(a, 'other', x, 'a', unnumbered=True)
    far = net.add_p2p(x, 'p1', y, 'p1', unnumbered=True)
    net.add_p2p(x, 'p2', y, 'p2', unnumbered=True)
    net.add_source(oracle_igp)
    agent = PortRoutes()
    agent.config = replace(agent.config, run_delay=50)
    net.add_agent(a, agent)
    sim = Simulation(Environment(), net)
    sim.at(100, cut.fail)
    if remote_failure:
        sim.at(125, far.fail)
    sim.run_until(124)
    rib = a.node.ribs[4]
    sim.run_until(126)
    if remote_failure:
        assert 'igp' in sim.timeline.stage_names(125)
        assert a.node.ribs[4] is rib
    sim.run_until(1000)
    assert _loss(sim, 1000) == 4800
    assert _fib_events(sim) == {(220, '10.0.0.4/32', ('p2',))}


def test_reference_agent_flap_before_run_settles_without_new_table():
    net = topology(numbered=False, families=(4,), fib_update_time=0.05)
    link = net.links[sorted(net.links)[0]]
    sim = Simulation(Environment(), net)
    sim.at(7, link.fail)
    sim.at(7 + 2**-11, link.restore)

    # The agent runs 0.001 after the cut, when the port is back. Its routes stay,
    # so the window it opened ends without another table.
    def installed():
        return all(
            device.resolver_outcomes[af].processed_epoch == epoch
            for device in net.state.devices.values()
            for af, epoch in device.resolver_input_epoch.items()
        )

    sim.run_until(7.0505)
    assert not installed()
    sim.run_until(7.0515)
    assert installed()
    sim.run_until(15)
    assert installed()
    assert not sim.timeline.select(kind=FibEvent, since=7)


def _loss(sim, end):
    series = sim.timeline.delivered_series('d')
    return sum(
        (80 - delivered) * (right - max(left, 100))
        for (left, delivered), right in zip(
            series, [*(at for at, _ in series[1:]), end], strict=True
        )
        if right > 100
    )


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
