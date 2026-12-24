"""Timed packet loss across a short link outage: single link and ECMP, with
the control plane (``fib_update_time``) and data plane (``local_repair``) knobs."""

from __future__ import annotations

from collections import Counter

import pytest

from netlab_sim._base.core import Environment
from netlab_sim._model import forwarding as fw
from netlab_sim._model.addressing import AddressFamily, to_int
from netlab_sim._model.network import Network
from netlab_sim._model.packets import PacketTemplate
from netlab_sim._runtime import Simulation

FAIL, RESTORE = 0.500, 0.550  # 50 ms outage


def build(links: int, **dev):
    net = Network()
    r1, r2 = net.add_device('R1', **dev), net.add_device('R2', **dev)
    r1.add_loopback('lo0', ipv4=['10.0.0.1/32'])
    r2.add_loopback('lo0', ipv4=['10.0.0.2/32'])
    nhs = []
    for i in range(links):
        net.add_p2p(
            r1,
            f'eth{i}',
            r2,
            f'eth{i}',
            ipv4=(f'10.1.{i}.0/31', f'10.1.{i}.1/31'),
            speed=10e9,
        )
        nhs.append((f'eth{i}', f'10.1.{i}.1'))
    r1.add_route('10.0.0.2/32', nhs)
    return net


def send_train(net, n=100, spacing=0.01, offset=0.005, **kw):
    """*n* packets, distinct flows, one every *spacing* s; returns traces by send time."""
    env = Environment()
    sim = Simulation(env, net)
    link0 = net.links['R1:eth0--R2:eth0']
    sim.at(FAIL, link0.fail)
    sim.at(RESTORE, link0.restore)
    src, _ = to_int('10.0.0.1')
    dst, _ = to_int('10.0.0.2')
    procs = []
    for k in range(n):
        pkt = PacketTemplate(AddressFamily.IPV4, src, dst, sport=40000 + k).to_packet()
        sim.at(offset + k * spacing, lambda p=pkt: procs.append(sim.send('R1', p)))
    sim.run_until(offset + n * spacing + 1)
    return [(offset + k * spacing, p.value) for k, p in enumerate(procs)], sim


def lost(traces):
    return [(t, tr.reason) for t, tr in traces if tr.outcome != fw.DELIVER]


class TestSingleLink:
    def test_exactly_the_packets_in_the_outage_are_lost(self):
        traces, _ = send_train(build(1))
        bad = lost(traces)
        assert [t for t, _ in bad] == [t for t, _ in traces if FAIL < t < RESTORE]
        assert {r for _, r in bad} == {fw.NO_ROUTE}  # interface DOWN withdrew the route
        assert len(bad) == 5

    def test_carrier_delay_keeps_routing_but_the_link_is_still_dead(self):
        net = build(1)
        for d in ('R1', 'R2'):
            net.devices[d].interface('eth0').configure(carrier_delay_down=0.1)
        traces, _ = send_train(net)
        bad = lost(traces)
        assert len(bad) == 5 and {r for _, r in bad} == {fw.LINK_DOWN}

    def test_a_packet_at_the_restore_instant_sees_the_old_state(self):
        traces, _ = send_train(build(1), n=1, spacing=1, offset=RESTORE)
        assert (
            traces[0][1].outcome == fw.DROP
        )  # ops and sends at t run before the derivation band


class TestEcmp:
    def test_instant_control_plane_loses_nothing(self):
        traces, _ = send_train(build(2, fib_update_time=0.0))
        assert lost(traces) == []

    def test_slow_control_plane_loses_flows_hashed_to_the_dead_leg(self):
        traces, _ = send_train(
            build(2, fib_update_time=0.1), n=1000, spacing=0.001, offset=0.0005
        )
        bad = lost(traces)
        assert {r for _, r in bad} == {fw.EGRESS_DOWN}
        assert all(FAIL < t < RESTORE for t, _ in bad)
        assert 10 <= len(bad) <= 40  # about half of the 50 packets in the window

    def test_control_plane_reaction_time_bounds_the_loss(self):
        traces, _ = send_train(
            build(2, fib_update_time=0.02), n=1000, spacing=0.001, offset=0.0005
        )
        bad = lost(traces)
        assert all(FAIL < t < FAIL + 0.02 for t, _ in bad)
        assert 3 <= len(bad) <= 17

    def test_local_repair_loses_nothing_with_a_slow_control_plane(self):
        traces, sim = send_train(
            build(2, fib_update_time=0.1, local_repair=True),
            n=1000,
            spacing=0.001,
            offset=0.0005,
        )
        assert lost(traces) == []
        via = Counter(tr.hops[0].egress for t, tr in traces if FAIL < t < RESTORE)
        assert via == {'eth1': 50}  # everything re-hashed onto the live leg
        assert sim.timeline.stage_names(FAIL) == ['carrier', 'l3']  # FIB still pending

    def test_local_repair_does_not_prune_before_local_detection(self):
        losses = []
        for repair in (False, True):
            net = build(2, local_repair=repair)
            net.devices['R1'].interface('eth0').configure(carrier_delay_down=0.1)
            traces, _ = send_train(net, n=1000, spacing=0.001, offset=0.0005)
            losses.append(lost(traces))
        # The short outage is never locally detected, so both modes drop
        # the same packets on the failed leg for the whole outage.
        assert losses[0] == losses[1]
        assert 10 <= len(losses[0]) <= 40
        assert {reason for _, reason in losses[0]} == {fw.LINK_DOWN}


class TestPlacementAgrees:
    def test_fluid_prunes_the_dead_leg_only_with_local_repair(self):
        for ff, expect_drop in ((False, True), (True, False)):
            net = build(2, fib_update_time=0.1, local_repair=ff)
            net.add_demand('d', 'R1', '10.0.0.2', 100e6)
            env = Environment()
            sim = Simulation(env, net)
            sim.at(FAIL, net.links['R1:eth0--R2:eth0'].fail)
            sim.run_until(0.52)  # inside the outage, before the FIB reacts
            rep = net.state.placement
            e1 = net.links['R1:eth1--R2:eth1'].edge('R1')
            if expect_drop:
                assert rep.dropped_by_reason[fw.EGRESS_DOWN] == pytest.approx(50e6)
                assert rep.utilization(e1) == pytest.approx(50e6 / 10e9)
            else:
                assert dict(rep.dropped_by_reason) == {}
                assert rep.utilization(e1) == pytest.approx(100e6 / 10e9)
                assert rep.delivered_total == pytest.approx(100e6)
