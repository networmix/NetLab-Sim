"""Protocol clock and directed transport integration through agent publication."""

from fractions import Fraction

from netlab_sim._core import Environment
from netlab_sim._model import contracts as c
from netlab_sim._model.igp import oracle_igp
from netlab_sim._model.network import Network
from netlab_sim._model.routing import Nexthop
from netlab_sim._runtime import Simulation
from tests.runtime.test_transport_integration import (
    Plugin,
    bind,
    command,
    local,
    observed,
    send_output,
    session,
    wire_network,
)


def test_fractional_timer_datagram_and_wakeup():
    net = wire_network(Fraction(3, 1000))
    config = c.AgentConfig(
        run_delay=Fraction(1, 1000), processing_delay=0.0, listen_ports=(179,)
    )
    send = c.AgentOutput(datagrams=(c.Datagram('e1', 'hello', port=179),))
    sim = bind(
        net,
        Plugin(
            config=config,
            initial=c.AgentOutput(timers=(c.TimerOp('send', Fraction(2, 1000)),)),
            actions=(('send', send),),
        ),
        Plugin(config=config),
    )
    sim.run_until(Fraction(7, 1000))
    (timer,) = observed(sim, kind=c.TimerFired)
    (delivery,) = observed(sim, 'R2', c.Delivery)
    assert timer.time == Fraction(2, 1000)
    # Fire at 2 ms, publish at 3 ms, arrive at 6 ms and process at 7 ms.
    assert delivery.time == Fraction(6, 1000)
    assert sim.state.devices['R1'].agents['wire'].state.runs[-1][0] == Fraction(3, 1000)
    assert sim.state.devices['R2'].agents['wire'].state.runs[-1][0] == Fraction(7, 1000)


def test_direct_datagrams_use_the_sending_direction():
    net = Network()
    a, b = net.add_device('A'), net.add_device('B')
    tx = b.add_ethernet('p', unnumbered=True)
    rx = a.add_ethernet('p', unnumbered=True)
    net.add_link(tx, rx, delay=19, delay_back=4)

    output = c.AgentOutput(datagrams=(c.Datagram('p', 'hello', port=179),))
    for device in (a, b):
        net.add_agent(device, Plugin(initial=output))
    sim = Simulation(Environment(), net)
    sim.run_until(20)
    for device, expected in (('A', 19), ('B', 4)):
        (delivery,) = observed(sim, device, c.Delivery)
        assert delivery.time == expected


def test_routed_session_sums_each_direction_over_its_path():
    net = Network()
    a, middle, b = (net.add_device(name) for name in ('R1', 'M', 'R2'))
    a.add_loopback('lo', ipv4=['10.0.0.1/32'])
    b.add_loopback('lo', ipv4=['10.0.0.2/32'])
    net.add_p2p(a, 'p', middle, 'p1', unnumbered=True, delay=4, delay_back=19)
    net.add_p2p(middle, 'p2', b, 'p', unnumbered=True, delay=2, delay_back=7)
    net.add_source(oracle_igp)

    sim = session(
        net=net,
        timeout=60,
        actions=(('send', send_output('from-a')),),
        b_actions=(('send', send_output('from-b')),),
    )
    sim.run_until(10)
    for device in ('R1', 'R2'):
        command(sim, 'send', device)
    sim.run_until(40)
    for device, payload, expected in (('R1', 'from-b', 36), ('R2', 'from-a', 16)):
        (entry,) = observed(sim, device, c.Delivery)
        assert (entry.time, entry.payload) == (expected, payload)


def test_port_outside_igp_carries_neighbor_messages_and_explicit_traffic():
    net = Network()
    a, middle, b = (net.add_device(name) for name in ('R1', 'M', 'R2'))
    b.add_loopback('lo', ipv4=['10.0.0.2/32'])
    net.add_p2p(a, 'to-middle', middle, 'p1', unnumbered=True, speed=100)
    net.add_p2p(middle, 'p2', b, 'to-middle', unnumbered=True, speed=100)
    direct = net.add_p2p(a, 'direct', b, 'direct', unnumbered=True, delay=4, speed=100)
    for device in (a, b):
        device.interface('direct').configure(igp=False)
    net.add_source(oracle_igp)
    net.add_demand('d', a.name, '10.0.0.2', 80)

    open_session = c.SessionOp(
        'open', local(net, 'R1', 'direct'), local(net, 'R2', 'direct'), timeout=20
    )
    listen = c.SessionOp('listen', local(net, 'R2', 'direct'))
    sim = bind(
        net,
        Plugin(initial=c.AgentOutput(sessions=(open_session,))),
        Plugin(initial=c.AgentOutput(sessions=(listen,))),
    )
    assert net.placement.carried[direct.edge(a.name)] == 0
    sim.run_until(4)
    (event,) = observed(sim, 'R2', c.SessionEvent)
    assert (event.time, event.state) == (4, c.ESTABLISHED)
    a.add_route('10.0.0.2/32', (Nexthop(interface='direct'),))
    sim.settle()
    assert net.placement.carried[direct.edge(a.name)] == 80
    assert sim.timeline.delivered_series('d')[-1][1] == 80
