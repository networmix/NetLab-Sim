"""Timer boundaries on the native simulation API."""

import pytest

from netlab_sim._core import Environment
from netlab_sim._model.addressing import AddressFamily, to_int
from netlab_sim._model.contracts import STATIC, NhtKey
from netlab_sim._model.igp import oracle_igp
from netlab_sim._model.network import Network
from netlab_sim._model.routing import Nexthop
from netlab_sim._runtime import FaultEvent, Schedule, Simulation
from netlab_sim._runtime.timeline import FibEvent

DIAMOND = ('AB', 'AC', 'BD', 'CD')
G = 10**9
CUT = 1.0


def build(
    edges=DIAMOND,
    *,
    demand=10,
    source='A',
    detection=0,
    fib=0.2,
    spf=None,
    numbered=False,
    repair=False,
):
    net = Network()
    devices = {}
    links = {}
    with net.batch():
        for name in sorted(set(''.join(edges))):
            dev = devices[name] = net.add_device(
                name, fib_update_time=fib, local_repair=repair and name == source
            )
            if spf is not None:
                dev.configure(
                    spf_delay=spf.get(name, 0) if isinstance(spf, dict) else spf
                )
            dev.add_loopback('lo0', ipv4=[f'10.0.0.{ord(name) - 64}/32'])
        for index, (a, b) in enumerate(edges):
            addresses = (
                (f'10.1.{index}.0/31', f'10.1.{index}.1/31') if numbered else None
            )
            links[a + b] = net.add_p2p(
                devices[a],
                f'eth{b}',
                devices[b],
                f'eth{a}',
                unnumbered=not numbered,
                ipv4=addresses,
                speed=11 * G,  # Capacity is in payload bit/s.
            )
            for left, right in ((a, b), (b, a)):
                delay = (
                    detection.get(left, 0) if isinstance(detection, dict) else detection
                )
                devices[left].interface(f'eth{right}').configure(
                    carrier_delay_down=delay
                )
        net.add_source(oracle_igp)
        net.add_demand('d', source, '10.0.0.4', demand * G)
    return Simulation(Environment(), net), links


def changes(sim):
    return list(sim.timeline.select(kind=FibEvent, since=CUT))


def lost_gb(sim, demand, end=2, *, start=CUT):
    series = sim.timeline.delivered_series('d')
    return sum(
        (demand - rate / G) * (right - max(left, start))
        for (left, rate), right in zip(
            series, [*(t for t, _ in series[1:]), end], strict=True
        )
        if right > start
    )


def test_fib_timer_starts_at_detection_with_zero_spf():
    sim, links = build(source='B', detection=0.05)
    sim.at(CUT, links['BD'].fail)
    sim.run_until(2)

    # B loses its direct path, A and D lose one equal-cost leg, and C
    # loses its route to B via D. No other forwarding entries change.
    events = changes(sim)
    assert {(e.device, e.prefix, e.nexthops) for e in events} == {
        ('A', '10.0.0.4/32', ('ethC',)),
        ('B', '10.0.0.3/32', ('ethA',)),
        ('B', '10.0.0.4/32', ('ethA',)),
        ('C', '10.0.0.2/32', ('ethA',)),
        ('D', '10.0.0.1/32', ('ethC',)),
        ('D', '10.0.0.2/32', ('ethC',)),
    }
    assert [e.time - CUT for e in events] == pytest.approx([0.25] * 6)
    assert lost_gb(sim, 10) == pytest.approx(2.5)


@pytest.mark.parametrize('second', [0.1, 0.2])
def test_pending_fib_installs_latest_table_at_original_deadline(second):
    sim, links = build(DIAMOND + ('AE', 'ED'), demand=6)
    sim.at(CUT, links['BD'].fail)
    sim.at(CUT + second, links['CD'].fail)
    sim.run_until(2)
    a = [e for e in changes(sim) if e.device == 'A' and e.prefix == '10.0.0.4/32']
    assert [(e.time, e.nexthops) for e in a] == [(CUT + 0.2, ('ethE',))]
    assert lost_gb(sim, 6) == pytest.approx(2 * second + 4 * (0.2 - second))


@pytest.mark.parametrize('numbered', [False, True])
@pytest.mark.parametrize('spf,elapsed,loss', [(0, 0.25, 1.25), (0.05, 0.30, 1.5)])
def test_spf_starts_when_the_change_is_learned(numbered, spf, elapsed, loss):
    sim, links = build(detection=0.05, spf=spf, numbered=numbered)
    sim.at(CUT, links['AB'].fail)
    sim.run_until(2)
    a = [e for e in changes(sim) if e.device == 'A']
    assert a
    assert {e.prefix for e in a} >= {'10.0.0.2/32'}
    assert [e.time - CUT for e in a] == pytest.approx([elapsed] * len(a))
    assert lost_gb(sim, 10) == pytest.approx(loss)


@pytest.mark.parametrize('second', [0.0625, 0.125])
def test_pending_spf_includes_changes_through_due_instant(second):
    sim, links = build(DIAMOND + ('AE', 'ED'), demand=6, spf=0.125, fib=0.25)
    sim.at(CUT, links['BD'].fail)
    sim.at(CUT + second, links['CD'].fail)
    sim.run_until(2)
    a = [e for e in changes(sim) if e.device == 'A' and e.prefix == '10.0.0.4/32']
    assert [(e.time, e.nexthops) for e in a] == [(CUT + 0.375, ('ethE',))]
    assert lost_gb(sim, 6) == pytest.approx(2 * second + 4 * (0.375 - second))


def test_pending_fib_does_not_consume_a_table_spf_has_not_produced():
    sim, links = build(detection=0, spf=0.125, fib=0.25)
    sim.at(CUT, links['AB'].fail)
    # First table is ready at 1.125 and installs at 1.375. The second
    # table (A--C also down) becomes ready at 1.4375 and installs at 1.6875.
    sim.at(CUT + 0.3125, links['AC'].fail)
    sim.run_until(2)
    a = [e for e in changes(sim) if e.device == 'A' and e.prefix == '10.0.0.2/32']
    assert [(e.time, e.nexthops) for e in a] == [
        (CUT + 0.375, ('ethC',)),
        (CUT + 0.6875, ()),
    ]


def test_node_failure_is_learned_one_link_at_a_time():
    sim, _ = build(DIAMOND + ('BX',), detection={'A': 0.5, 'D': 0.5, 'X': 0.05}, fib=0)
    sim.failures(Schedule([FaultEvent((('device', 'B'),), CUT, None)]), 2)
    sim.run_until(2)
    a = [(e.time, e.prefix, e.nexthops) for e in changes(sim) if e.device == 'A']
    assert a == [
        (CUT + 0.05, '10.0.0.24/32', ()),
        (CUT + 0.5, '10.0.0.2/32', ()),
        (CUT + 0.5, '10.0.0.4/32', ('ethC',)),
    ]
    assert lost_gb(sim, 10) == pytest.approx(2.5)


def test_failed_node_detection_precedes_fib_installation():
    sim, _ = build(detection=0.5)
    sim.at(CUT, lambda: sim.network.device('B').configure(enabled=False))
    sim.run_until(2)
    a = [
        (e.time, e.nexthops)
        for e in changes(sim)
        if e.device == 'A' and e.prefix == '10.0.0.4/32'
    ]
    assert a == [(CUT + 0.7, ('ethC',))]
    assert lost_gb(sim, 10) == pytest.approx(3.5)


def test_failed_bundle_partner_waits_for_the_live_members_to_report():
    net = Network()
    a, b, c, d = (net.add_device(name) for name in 'ABCD')
    d.add_loopback('lo0', ipv4=['10.0.0.4/32'])
    net.add_lag(
        a, 'po', ['m1', 'm2'], b, 'po', ['m1', 'm2'], min_links=2, unnumbered=True
    )
    a.interface('m1').configure(carrier_delay_down=0.25)
    a.interface('m2').configure(carrier_delay_down=0.5)
    for left, right in ((a, c), (c, d), (b, d)):
        net.add_p2p(left, f'eth{right.name}', right, f'eth{left.name}', unnumbered=True)
    d.interface('ethB').configure(carrier_delay_down=0.5)
    net.add_source(oracle_igp)
    net.add_demand('d', 'A', '10.0.0.4', 10 * G)
    sim = Simulation(Environment(), net)
    sim.at(CUT, lambda: b.configure(enabled=False))
    sim.run_until(2)
    events = [e for e in changes(sim) if e.device == 'A' and e.prefix == '10.0.0.4/32']
    assert [(e.time, e.nexthops) for e in events] == [(CUT + 0.25, ('ethC',))]
    assert lost_gb(sim, 10) == pytest.approx(5 * 0.25)


def test_link_restored_before_detection_changes_no_table():
    sim, links = build(detection=0.1)
    sim.at(CUT, links['AB'].fail)
    sim.at(CUT + 0.02, links['AB'].restore)
    sim.run_until(2)
    assert changes(sim) == []
    assert lost_gb(sim, 10) == pytest.approx(0.1)
    assert max(
        e.max_utilization for e in sim.timeline.placement_events()
    ) == pytest.approx(5 / 11)


@pytest.mark.parametrize('remote_detection', [0.01, 0.05])
def test_local_repair_waits_for_sending_router_detection(remote_detection):
    sim, links = build(detection={'A': 0.05, 'B': remote_detection}, repair=True)
    sim.at(CUT, links['AB'].fail)
    sim.run_until(2)
    assert lost_gb(sim, 10) == pytest.approx(0.25)
    series = sim.timeline.delivered_series('d')
    delivered = {t: rate / G for t, rate in series}
    assert delivered[CUT] == 5
    assert delivered[CUT + 0.05] == 10
    a = [e.time for e in changes(sim) if e.device == 'A' and e.prefix == '10.0.0.2/32']
    assert a == pytest.approx([CUT + remote_detection + 0.2])


def test_native_spf_delays_are_independent_per_device():
    sim, links = build(detection=0.0625, spf={'B': 0.125}, fib=0.25)
    sim.at(CUT, links['BD'].fail)
    sim.run_until(2)
    a_and_b = [
        (e.device, e.time)
        for e in changes(sim)
        if e.prefix == '10.0.0.4/32' and e.device in ('A', 'B')
    ]
    assert a_and_b == [('A', CUT + 0.3125), ('B', CUT + 0.4375)]


def test_new_timer_settings_do_not_move_a_pending_deadline():
    sim, links = build(DIAMOND + ('AE', 'ED'), demand=6, spf=0.125, fib=0.25)
    a = sim.network.device('A')
    sim.at(CUT, links['BD'].fail)
    sim.at(CUT + 0.03125, lambda: a.configure(spf_delay=0))
    sim.at(CUT + 0.0625, links['CD'].fail)
    sim.at(CUT + 0.1875, lambda: a.configure(fib_update_time=0))
    sim.at(CUT + 0.25, links['CD'].restore)
    sim.run_until(2)
    events = [e for e in changes(sim) if e.device == 'A' and e.prefix == '10.0.0.4/32']
    assert [(e.time, e.nexthops) for e in events] == [
        (CUT + 0.375, ('ethC', 'ethE')),
    ]


def test_fib_publishes_both_address_families_in_one_commit():
    net = Network()
    a = net.add_device('A', fib_update_time=0.25)
    sim = Simulation(Environment(), net)

    sim.at(CUT, lambda: a.add_route('10.0.0.1/32', [Nexthop.blackhole()]))
    sim.at(CUT + 0.125, lambda: a.add_route('2001:db8::1/128', [Nexthop.blackhole()]))
    sim.run_until(2)
    events = changes(sim)
    assert [(e.time, e.prefix, e.action) for e in events] == [
        (CUT + 0.25, '10.0.0.1/32', 'install'),
        (CUT + 0.25, '2001:db8::1/128', 'install'),
    ]
    assert events[0].seq == events[1].seq


@pytest.mark.parametrize('setting', ['spf_delay', 'fib_update_time'])
@pytest.mark.parametrize('invalid', [-1, float('inf'), float('nan')])
def test_device_timer_requires_finite_nonnegative_seconds(setting, invalid):
    net = Network()
    before = net.state
    with pytest.raises(
        ValueError, match=rf'^{setting} must be finite and non-negative'
    ):
        net.add_device('A', **{setting: invalid})
    assert net.state is before
    a = net.add_device('A', **{setting: 0.125})
    before = net.state
    with pytest.raises(
        ValueError, match=rf'^{setting} must be finite and non-negative'
    ):
        a.configure(**{setting: invalid})
    assert net.state is before
    assert getattr(a.node.config, setting) == 0.125


def test_unreported_node_outage_does_not_start_other_routers_spf():
    sim, links = build(detection=0.125, spf=0.125, fib=0.25)
    for left, right in ('AC', 'CA'):
        sim.network.device(left).interface(f'eth{right}').configure(
            carrier_delay_down=0
        )
    sim.settle()
    b = sim.network.device('B')
    sim.at(CUT, lambda: b.configure(enabled=False))
    sim.at(CUT + 0.03125, lambda: b.configure(enabled=True))
    sim.at(CUT + 0.0625, links['AC'].fail)
    sim.run_until(2)
    a = [
        (e.time, e.nexthops)
        for e in changes(sim)
        if e.device == 'A' and e.prefix == '10.0.0.4/32'
    ]
    assert a == [(CUT + 0.0625 + 0.125 + 0.25, ('ethB',))]


@pytest.mark.parametrize(
    'duration,detection,spf,loss', [(0.02, 0.1, 0.3, 0.1), (5, 9, 1, 25)]
)
def test_unreported_node_outage_preserves_all_routing_tables(
    duration, detection, spf, loss
):
    sim, _ = build(detection=detection, spf=spf)
    b = sim.network.device('B')
    original = b.node
    sim.at(CUT, lambda: b.configure(enabled=False))
    sim.at(CUT + duration, lambda: b.configure(enabled=True))
    sim.run_until(CUT + duration / 2)
    assert b.node.ribs is original.ribs
    assert b.node.fibs is original.fibs
    assert b.node.l3_interfaces is original.l3_interfaces
    assert b.node.resolver_input_epoch is original.resolver_input_epoch
    end = CUT + duration + detection + spf + 1
    sim.run_until(end)
    assert not changes(sim)
    assert b.node.ribs is original.ribs
    assert b.node.fibs is original.fibs
    assert lost_gb(sim, 10, end) == pytest.approx(loss)


def test_unreported_node_outage_preserves_nht_result_object():
    sim, _ = build(detection=9, numbered=True)
    b = sim.network.device('B')
    sim.run_until(0.5)
    client = b.nht_client()
    key = client.register(
        NhtKey(STATIC, AddressFamily.IPV4, to_int('10.1.2.1')[0])
    )  # D's B–D port
    before = client.result(key)
    assert before.eligible

    sim.at(CUT, lambda: b.configure(enabled=False))
    sim.at(CUT + 0.02, lambda: b.configure(enabled=True))
    sim.run_until(CUT + 0.01)
    assert not b.enabled
    assert client.result(key) is before
    sim.run_until(3)
    assert b.enabled
    assert client.result(key) == before


@pytest.mark.parametrize('repair_during_stop', [False, True])
def test_detection_of_older_cut_does_not_report_short_node_stop(repair_during_stop):
    sim, links = build(
        ('AB', 'AD', 'BD'), detection={'A': 50, 'B': 50, 'D': 15}, fib=200, spf=10
    )
    a = sim.network.device('A')
    original = a.node.fibs
    sim.at(10, links['AD'].fail)
    sim.at(20, lambda: a.configure(enabled=False))
    if repair_during_stop:
        sim.at(23, links['AD'].restore)
    sim.at(30, lambda: a.configure(enabled=True))
    sim.run_until(26)
    assert not a.node.oper.failure_reported
    assert a.node.fibs is original
    sim.run_until(300)
    assert [
        (e.time, e.nexthops)
        for e in changes(sim)
        if e.device == 'A' and e.prefix == '10.0.0.4/32'
    ] == ([] if repair_during_stop else [(240, ('ethB',))])


def test_another_change_cannot_clear_an_unreported_failed_router():
    sim, links = build(detection=9, spf=0.5)
    net = sim.network
    net.device('C').interface('ethD').configure(carrier_delay_down=0.05)
    net.device('D').interface('ethC').configure(carrier_delay_down=0.05)
    b = net.device('B')
    original = b.node
    sim.at(CUT, lambda: b.configure(enabled=False))
    sim.at(2, links['CD'].fail)
    sim.at(6, lambda: b.configure(enabled=True))
    sim.run_until(5)
    assert b.node.ribs is original.ribs
    assert b.node.fibs is original.fibs
    sim.run_until(8)
    assert sim.network.placement.delivered_total == 10 * G
    assert [rate for time, rate in sim.timeline.delivered_series('d') if time >= 6] == [
        10 * G
    ]
    # The retained B→D entry forwards immediately. B's own SPF still updates
    # the stale ECMP route to C, which no other router's timer can repair.
    assert [
        (e.time, e.nexthops)
        for e in changes(sim)
        if e.device == 'B' and e.prefix == '10.0.0.3/32'
    ] == [(6.7, ('ethA',))]


def test_reported_router_clears_and_rebuilds_on_its_own_timers():
    sim, _ = build(
        DIAMOND + ('BX',), detection={'A': 9, 'D': 9, 'X': 0.125}, spf=0.125, fib=0.25
    )
    net = sim.network
    net.device('X').interface('ethB').configure(carrier_delay_up=2)
    b = net.device('B')
    sim.at(CUT, lambda: b.configure(enabled=False))
    sim.at(2, lambda: b.configure(enabled=True))
    sim.run_until(3)
    assert [
        (e.time, e.action, e.nexthops)
        for e in changes(sim)
        if e.device == 'B' and e.prefix == '10.0.0.4/32'
    ] == [
        (1.375, 'withdraw', ()),
        (2.375, 'install', ('ethD',)),
    ]
    assert lost_gb(sim, 10, 3) == pytest.approx(5 * 1.375)


def test_reported_node_outage_clears_connected_and_local_fib_entries():
    sim, _ = build(
        DIAMOND + ('BX',),
        detection={**dict.fromkeys('ABCD', 9), 'X': 0.05},
        numbered=True,
    )
    b = sim.network.device('B')
    before = b.fib(AddressFamily.IPV4)
    assert before.entries.get(to_int('10.1.2.0')[0], 31) is not None
    assert before.entries.get(to_int('10.0.0.2')[0], 32) is not None
    sim.at(CUT, lambda: b.configure(enabled=False))

    sim.run_until(CUT + 0.24)
    assert b.fib(AddressFamily.IPV4) is before
    sim.run_until(CUT + 0.25)
    assert not b.fib(AddressFamily.IPV4).entries.items()
    assert not b.fib(AddressFamily.IPV6).entries.items()
    withdrawn = [e for e in changes(sim) if e.device == 'B']
    assert [(e.time, e.action) for e in withdrawn] == [(CUT + 0.25, 'withdraw')] * len(
        before.entries.items()
    )


def test_unreported_outage_after_reported_outage_does_not_clear_fib():
    sim, _ = build(
        DIAMOND + ('BX',), detection={**dict.fromkeys('ABCD', 9), 'X': 0.05}, spf=0.3
    )
    b = sim.network.device('B')
    for when, enabled in ((CUT, False), (2, True), (4, False), (4.02, True)):
        sim.at(when, lambda enabled=enabled: b.configure(enabled=enabled))
    sim.run_until(6)

    # Confirm the first outage cleared B's route and that B rebuilt on return.
    b_to_d = [e for e in changes(sim) if e.device == 'B' and e.prefix == '10.0.0.4/32']
    assert [e.action for e in b_to_d] == ['withdraw', 'install']
    assert [e.time for e in b_to_d] == pytest.approx([CUT + 0.25, 2.5])
    assert not sim.timeline.select(kind=FibEvent, since=3)
    assert lost_gb(sim, 10, 6, start=3) == pytest.approx(0.1)


def test_failed_router_cannot_report_its_own_cut_port():
    sim, links = build(
        DIAMOND + ('BX',), detection={'A': 0.5, 'D': 0.5, 'X': 0.05, 'B': 0.01}, fib=0
    )
    sim.at(CUT, lambda: sim.network.device('B').configure(enabled=False))
    sim.at(CUT, links['AB'].fail)
    sim.run_until(2)
    assert [
        (e.time, e.nexthops)
        for e in changes(sim)
        if e.device == 'A' and e.prefix == '10.0.0.4/32'
    ] == [(1.5, ('ethC',))]
    assert lost_gb(sim, 10) == pytest.approx(2.5)


def test_repaired_link_hold_down_starts_when_the_router_returns():
    sim, links = build(detection=0.01, fib=0)
    b = sim.network.device('B')
    b.interface('ethA').configure(carrier_delay_up=0.5)
    sim.at(0.5, links['AB'].fail)
    sim.at(CUT, lambda: b.configure(enabled=False))
    sim.at(2, links['AB'].restore)
    sim.at(3, lambda: b.configure(enabled=True))
    sim.run_until(5)
    assert [
        (e.time, e.nexthops)
        for e in changes(sim)
        if e.device == 'A' and e.time >= 3 and e.prefix == '10.0.0.4/32'
    ] == [(3.5, ('ethB', 'ethC'))]


@pytest.mark.parametrize('up_b', [0.2, 0.3])
def test_one_sided_return_does_not_start_spf_or_fib(up_b):
    sim, links = build(detection=0.05, spf=0.05)
    net = sim.network
    net.device('A').interface('ethB').configure(carrier_delay_up=0.1)
    net.device('B').interface('ethA').configure(carrier_delay_up=up_b)
    sim.at(CUT, links['AB'].fail)
    sim.at(2, links['AB'].restore)
    sim.run_until(3)
    a = [
        e
        for e in changes(sim)
        if e.device == 'A' and e.time >= 2 and e.prefix == '10.0.0.4/32'
    ]
    assert [e.nexthops for e in a] == [('ethB', 'ethC')]
    assert [e.time for e in a] == pytest.approx([2 + up_b + 0.05 + 0.2])


def test_losing_one_bundle_member_does_not_start_spf():
    net = Network()
    a, b, c, d = (
        net.add_device(name, fib_update_time=0.2, spf_delay=0.05) for name in 'ABCD'
    )
    for index, dev in enumerate((a, b, c, d), 1):
        dev.add_loopback('lo', ipv4=[f'10.0.0.{index}/32'])
    _, _, members = net.add_lag(
        a, 'po', ['m1', 'm2'], b, 'po', ['m1', 'm2'], unnumbered=True
    )
    links = {
        left.name + right.name: net.add_p2p(
            left, f'eth{right.name}', right, f'eth{left.name}', unnumbered=True
        )
        for left, right in ((a, c), (b, d), (c, d))
    }
    net.add_source(oracle_igp)
    net.add_demand('d', 'A', '10.0.0.4', 10 * G)
    sim = Simulation(Environment(), net)
    sim.at(CUT, members[0].fail)
    sim.at(CUT + 0.03, links['CD'].fail)
    sim.run_until(2)
    a_fib = [e for e in changes(sim) if e.device == 'A' and e.prefix == '10.0.0.4/32']
    assert [e.nexthops for e in a_fib] == [('po',)]
    assert [e.time for e in a_fib] == pytest.approx([1.28])
    assert lost_gb(sim, 10) == pytest.approx(1.25)


def test_numbered_interface_return_can_start_its_connected_table_timer():
    sim, links = build(detection=0, spf=0.125, fib=0.25, numbered=True)
    net = sim.network
    net.device('A').interface('ethB').configure(carrier_delay_up=0.125)
    net.device('B').interface('ethA').configure(carrier_delay_up=0.25)
    sim.at(CUT, links['AB'].fail)
    sim.at(2, links['AB'].restore)
    sim.run_until(3)
    a = [e for e in changes(sim) if e.device == 'A' and e.time >= 2]
    restored = {e.prefix: (e.time, e.nexthops) for e in a}
    assert restored['10.1.0.0/31'] == (2.5, ('ethB',))
    assert restored['10.0.0.4/32'] == (2.5, ('ethB 10.1.0.1', 'ethC 10.1.1.1'))


@pytest.mark.parametrize('oracle', [False, True])
@pytest.mark.parametrize('off_at', [0.875, 1])
def test_pending_fib_resumes_after_unreported_outage(oracle, off_at):
    net = Network()
    a = net.add_device('A', fib_update_time=0.25, spf_delay=0.125)
    if oracle:
        net.add_source(oracle_igp)
    sim = Simulation(Environment(), net)
    sim.at(0.75, lambda: a.add_route('192.0.2.0/24', [Nexthop.blackhole()]))
    sim.at(off_at, lambda: a.configure(enabled=False))
    sim.at(1.125, lambda: a.configure(enabled=True))
    sim.run_until(2)
    assert [(e.time, e.prefix) for e in changes(sim)] == [
        ((1.5 if oracle else 1.375), '192.0.2.0/24')
    ]


def test_static_route_added_during_unreported_outage_starts_window_on_return():
    net = Network()
    a = net.add_device('A', fib_update_time=50)
    sim = Simulation(Environment(), net)
    sim.at(10, lambda: a.configure(enabled=False))
    sim.at(20, lambda: a.add_route('192.0.2.0/24', [Nexthop.blackhole()]))
    sim.at(30, lambda: a.configure(enabled=True))
    sim.run_until(100)
    assert [(e.time, e.prefix) for e in changes(sim)] == [(80, '192.0.2.0/24')]


def test_addressless_isolated_device_does_not_schedule_global_spf():
    sim, links = build(spf=0.125, fib=0.25)
    sim.at(CUT, lambda: sim.network.add_device('Z'))
    sim.at(CUT + 0.0625, links['BD'].fail)
    sim.run_until(2)
    a = [e for e in changes(sim) if e.device == 'A' and e.prefix == '10.0.0.4/32']
    assert [(e.time, e.nexthops) for e in a] == [(CUT + 0.4375, ('ethC',))]


@pytest.mark.parametrize('cut', [11, 25])
def test_reported_router_starts_with_a_port_lost_during_its_outage(cut):
    # The cut may precede or follow B's report at 20. A fresh start
    # must not show a working A-D port for another detection interval.
    sim, links = build(('AB', 'AD', 'BD'), detection=10)
    a = sim.network.device('A')
    sim.at(10, lambda: a.configure(enabled=False))
    sim.at(cut, links['AD'].fail)
    sim.at(30, lambda: a.configure(enabled=True))
    sim.run_until(26)
    assert a.node.oper.failure_reported
    port = a.node.interfaces['ethD'].oper
    assert not port.carrier_raw and port.carrier_effective
    sim.run_until(31)
    port = a.node.interfaces['ethD'].oper
    assert not port.carrier_effective
    assert port.lost_since == 30
