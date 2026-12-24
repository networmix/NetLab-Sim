"""Open/R 81dae4ca2 scenario ports. File references are relative to openr/."""

from fractions import Fraction
from random import Random

import pytest

from netlab_sim._agents import OpenRAgent, OpenRConfig
from netlab_sim._agents.open_r import Edge, Publication, routes
from netlab_sim._base.core import Environment
from netlab_sim._model import contracts as c
from netlab_sim._model.igp import oracle_igp
from netlab_sim._model.network import Network
from netlab_sim._model.state import PMap
from netlab_sim._runtime import Simulation
from tests.agents.fixtures import normalized_fibs, normalized_rows
from tests.agents.test_locality import guard


def ip(i):
    return 0x0A000001 + i


def lab(size, edges, *, carrier=0, oracle=False, **options):
    assert 2 <= size <= 12 and len(edges) <= 36
    net = Network()
    net.clock = lambda: 0
    devices = []
    names = [[] for _ in range(size)]
    links = []
    with net.batch():
        for i in range(size):
            device = net.add_device(f'r{i}')
            device.add_loopback('lo', ipv4=(f'10.0.0.{i + 1}/32',))
            devices.append(device)
        for k, (a, b, metric) in enumerate(edges):
            ends = []
            for i, side in zip((a, b), 'ab', strict=True):
                port = f'{side}{k}'
                names[i].append(port)
                ends.append(
                    devices[i].add_ethernet(
                        port,
                        speed=1000,
                        unnumbered=True,
                        metric=metric,
                        carrier_delay_down=carrier,
                    )
                )
            links.append(net.add_link(*ends, delay=Fraction(1, 1000)))
    if oracle:
        net.add_source(oracle_igp)
    else:
        for i, ports in enumerate(names):
            net.add_agent(
                f'r{i}',
                OpenRAgent(
                    OpenRConfig(ip(i), tuple(ports), heartbeat_start=0, **options)
                ),
            )
    sim = Simulation(Environment(initial_time=-10), net, keep_roots=1)
    return sim, links


def state(sim, i):
    return sim.state.devices[f'r{i}'].agents['open_r'].state


def test_decision_simple_ring(monkeypatch):
    # decision/tests/SpfSolverTest.cpp:1539-1575 (ShortestPathTest).
    sim, _ = lab(4, [(0, 1, 10), (0, 2, 10), (1, 3, 10), (2, 3, 10)])
    guard(monkeypatch, sim)
    sim.run_until(0)
    assert sum(len(state(sim, i).rows) for i in range(4)) == 12
    assert [
        (r.metric, [h.interface for h in r.nexthops]) for r in state(sim, 0).rows
    ] == [(10, ['a0']), (10, ['a1']), (20, ['a0', 'a1'])]


def test_both_port_names_and_the_larger_cost():
    # decision/tests/LinkTest.cpp:45-60 plus mismatched return port.
    for remote in ('if1', 'other'):
        db = PMap(
            {
                1: Publication(1, (1, 1), (Edge('if1', 2, 'if2', 10),)),
                2: Publication(2, (1, 1), (Edge('if2', 1, remote, 20),)),
            }
        )
        assert [r.metric for r in routes(1, db)] == ([20] if remote == 'if1' else [])


def test_ring_flood_and_resync():
    # kvstore/tests/KvStoreThriftTest.cpp:791-865. Each writer has one
    # distinct key. Here channels are duplex, so also break one side of the ring.
    sim, links = lab(3, [(0, 1, 1), (1, 2, 1), (2, 0, 1)])
    sim.run_until(0)
    for i in range(3):
        assert len(state(sim, i).database) == 3
    links[2].fail()
    sim.run_until(1)
    assert state(sim, 2).database[ip(0)] == state(sim, 0).database[ip(0)]
    assert len(state(sim, 0).database[ip(2)].edges) == 1
    assert state(sim, 0).rows[-1].metric == 2


def test_spark_hold_while_carrier_stays_up():
    # spark/tests/SparkTest.cpp:1011-1047 (HeartbeatTimerExpireTest).
    sim, links = lab(2, [(0, 1, 1)], carrier=40)
    sim.run_until(0)
    links[0].fail()
    sim.run_until(29)
    for i in range(2):
        assert state(sim, i).database[ip(i)].edges
    sim.run_until(30)
    for i in range(2):
        assert not state(sim, i).database[ip(i)].edges


@pytest.mark.parametrize('oracle', [False, True])
def test_each_loopback_tracks_its_own_advertisement(oracle):
    sim, links = lab(2, [(0, 1, 7)], oracle=oracle)
    sim.run_until(0)
    sim.network.device('r1').add_loopback('extra', ipv4=('10.0.0.3/32',))
    dev = sim.network.device('r0')
    client = dev.nht_client()
    primary, extra = (c.NhtKey(c.STATIC, 4, ip(i), igp_loopback=True) for i in (1, 2))
    client.register(primary)
    client.register(extra)
    sim.run_until(1)
    # The oracle originates both addresses. Open/R advertises only the
    # configured loopback, even if the device has another local address.
    assert client.result(primary).cost == 7
    assert client.result(extra).eligible == oracle
    links[0].fail()
    sim.run_until(Fraction(3, 2))
    # Only Open/R holds the published route for a second after SPF.
    assert client.result(primary).eligible == (not oracle)
    assert not client.result(extra).eligible
    sim.run_until(3)
    assert not client.result(primary).eligible


def test_parallel_adjacencies_and_delayed_deletion():
    # link-monitor/tests/LinkMonitorTest.cpp:1294-1342 (ParallelAdj)
    # and fib/tests/FibTest.cpp:1436-1468,1573-1623 (successful updates
    # and eventual withdrawal, without injecting a programming error).
    sim, links = lab(
        2,
        [(0, 1, 1), (0, 1, 1)],
        linkflap_initial_backoff=0,
        fastinit_hello_time=Fraction(1, 100),
        link_up_delay=0,
        adjacency_delay=0,
    )
    sim.run_until(0)
    assert len(state(sim, 0).rows[0].nexthops) == 2
    assert len(state(sim, 0).sessions) == 1
    links[0].fail()
    sim.run_until(1)
    assert [h.interface for h in state(sim, 0).rows[0].nexthops] == ['a1']
    links[1].fail()
    sim.run_until(Fraction(3, 2))
    assert not state(sim, 0).database[ip(0)].edges
    assert len(state(sim, 0).rows) == 1
    links[0].restore()
    sim.run_until(3)
    assert [h.interface for h in state(sim, 0).rows[0].nexthops] == ['a0']
    links[0].fail()
    sim.run_until(5)
    assert not state(sim, 0).rows


@pytest.mark.parametrize('slow', [0, 1])
def test_each_peer_selects_its_own_parallel_session(slow):
    # LinkMonitor.cpp:726-735,786-835. Only the fast end loses adjacency.
    sim, links = lab(3, [(0, 1, 1), (0, 1, 1), (1, 2, 1)], carrier=0.02)
    sim.network.device(f'r{slow}').interface('ab'[slow] + '0').configure(
        carrier_delay_down=0.2
    )
    sim.run_until(0)
    links[0].fail()
    sim.run_until(0.06)
    links[0].restore()
    sim.run_until(0.25)
    for i, prefix in enumerate('ab'):
        assert prefix + ('0' if i == slow else '1') in state(sim, i).sessions
    links[2].fail()
    sim.run_until(0.5)
    assert state(sim, 0).database[ip(1)] == state(sim, 1).database[ip(1)]
    assert not any(e.peer == ip(2) for e in state(sim, 0).database[ip(1)].edges)


def test_restarted_origin_wins_against_its_old_publication():
    sim, links = lab(3, [(0, 1, 1), (1, 2, 1), (0, 2, 4)], linkflap_initial_backoff=0)
    sim.run_until(0)
    before = state(sim, 0).database[ip(1)]
    sim.network.device('r1').configure(enabled=False)
    sim.run_until(2)
    links[1].fail()
    sim.agents.reset_agent('r1', 'open_r', purge=True)
    sim.network.device('r1').configure(enabled=True)
    sim.run_until(6)
    latest = state(sim, 0).database[ip(1)]
    assert latest.version > before.version
    assert latest == state(sim, 1).database[ip(1)]
    assert [e.peer for e in latest.edges] == [ip(0)]
    assert state(sim, 0).rows[-1].metric == 4


@pytest.mark.slow
@pytest.mark.parametrize('size', [5, 8, 12])
def test_all_single_failures(size):
    rng = Random(1700 + size)
    edges = [(i, (i + 1) % size, 1) for i in range(size)] + [(0, 1, 1)]
    for _ in range(size // 2):
        a, b = rng.sample(range(size), 2)
        edges.append((a, b, rng.randint(1, 3)))
    for cut in range(-1, len(edges) + size):
        print('size', size, 'cut', cut, flush=True)
        sim, links = lab(size, edges)
        oracle, other = lab(size, edges, oracle=True)
        failed = None
        for run, wires in ((sim, links), (oracle, other)):
            run.run_until(0)
            if cut >= len(edges):
                failed = f'r{cut - len(edges)}'
                run.network.device(failed).configure(enabled=False)
            elif cut >= 0:
                wires[cut].fail()
            run.run_until(3)
        for name in sim.state.devices:
            if name == failed:
                continue
            assert normalized_rows(
                sim.network, name, c.ClientId('open_r')
            ) == normalized_rows(oracle.network, name, c.IGP), (cut, name)
            assert normalized_fibs(sim.network, name) == normalized_fibs(
                oracle.network, name
            ), (cut, name)


def test_publication_order_prefers_a_new_withdrawal_to_an_old_link():
    edge = Edge('a', ip(1), 'b', 1)
    old = Publication(ip(0), (1, 7), (edge,))
    new = Publication(ip(0), (2, 1), ())
    tied = Publication(ip(0), (1, 7), ())
    assert new.newer_than(old)
    assert not old.newer_than(new)
    assert old.newer_than(tied)
    assert not tied.newer_than(old)
    assert not old.newer_than(old)
