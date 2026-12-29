"""How placement accounts encapsulated packets, whatever put the headers on."""

from dataclasses import fields, replace
from fractions import Fraction

import pytest

from netlab_sim._model import flows
from netlab_sim._model import forwarding as fw
from netlab_sim._model.addressing import to_int
from netlab_sim._model.igp import oracle_igp
from netlab_sim._model.network import Network, _View
from netlab_sim._model.packets import (
    SRH,
    TRANSIT,
    IPv6Packet,
    PacketTemplate,
)
from netlab_sim._model.srv6 import PolicyRef


def _chain():
    net = Network()
    devices = {name: net.add_device(name) for name in ('R1', 'R2', 'R3', 'R4')}
    for i, dev in enumerate(devices.values(), 1):
        dev.add_loopback('lo', ipv4=[f'10.0.0.{i}/32'], ipv6=[f'2001:db8::{i}/128'])
    links = []
    for a, b in zip(('R1', 'R2', 'R3'), ('R2', 'R3', 'R4'), strict=True):
        links.append(
            net.add_p2p(devices[a], b, devices[b], a, unnumbered=True, speed=1e9)
        )
    net.add_source(oracle_igp)
    net.converge()
    return net, [link.edge(f'R{i}') for i, link in enumerate(links, 1)]


def test_every_template_field_separates_classes():
    template = PacketTemplate(4, 1, 2)
    demand = flows.Demand('d', 'R1', 2, 4, 100e6, template=template)
    for field in fields(template):
        if field.name == 'srh':
            value = SRH((3,), 0, 0)
        elif field.name == 'inner':
            value = PacketTemplate(4, 2, 3)
        elif field.name == 'af':
            value = 6
        else:
            value = getattr(template, field.name) + 1
        changed = replace(template, **{field.name: value})
        assert replace(demand, template=changed).class_key != demand.class_key, (
            field.name
        )


def test_hash_accounts_the_transmitted_stack(monkeypatch):
    net, edges = _chain()
    net.add_demand('d', 'R1', '10.0.0.4', 100e6, mode=flows.HASH)

    def step(view, packet, *args, **_context):
        device = view.name
        if device == 'R4':
            return fw.StepResult(fw.DELIVER, packet=packet)
        i = int(device[1:]) - 1
        if device == 'R1':
            packet = IPv6Packet(1, 2, 4, payload=packet)
        elif device == 'R2':
            packet = replace(packet, next_header=43, srh=SRH((3,), 0, 0))
        else:
            packet = packet.payload
        return fw.StepResult(
            fw.TRANSMIT, edge_id=edges[i], peer=(f'R{i + 2}', 'ingress'), packet=packet
        )

    monkeypatch.setattr(fw, 'forward_ip', step)
    monkeypatch.setattr(
        fw, 'receive_frame', lambda d, _i, f, **_context: step(d, f.payload)
    )
    report = flows.derive_placement(net.state).placement
    assert [report.wire_offered[e] for e in edges] == pytest.approx(
        [107.4e6, 109.8e6, 103.4e6]
    )
    assert [report.wire_carried[e] for e in edges] == pytest.approx(
        [107.4e6, 109.8e6, 103.4e6]
    )
    assert [report.carried[e] for e in edges] == [100e6] * 3
    assert report.delivered_total == 100e6


def _plain(af=4, dst='10.0.0.4'):
    """The state of a bare packet with 1000 bytes of payload."""
    template = PacketTemplate(af, 0, to_int(dst)[0], payload_size=1000)
    return flows._state_from_packet(template.to_packet(), TRANSIT)


def _outer(dst, entries=()):
    """The same packet inside an IPv6 header, with these SRH entries if any."""
    inner = flows._packet_from_token(_plain().wire)
    srh = SRH(entries, 0, len(entries) - 1) if entries else None
    packet = IPv6Packet(0, dst, 43 if srh else 4, payload=inner, srh=srh)
    return flows._state_from_packet(packet, TRANSIT)


def _place(net, monkeypatch, step):
    """The placement when *step* takes the place of the forwarding decision."""
    monkeypatch.setattr(flows, '_forward_edges', step)
    return flows.derive_placement(replace(net.state, placement=None)).placement


def _tunnel(entries=()):
    """R1 encapsulates, R3 decapsulates; the FIB, MTU and links stay real."""

    def step(state, device, packet_state, **_context):
        if device == 'R1':
            packet_state = _outer(to_int('2001:db8::4')[0], entries)
        elif device == 'R3':
            packet_state = _plain()
        return flows._egress_edges(state, device, packet_state, _View(state, device))

    return step


def _graph_step(graph, visited=None):
    """Ordered transitions keyed by (device, forwarding state)."""

    def step(_state, device, packet_state, **_context):
        vertex = (device, packet_state)
        if visited is not None:
            visited.append(vertex)
        legs = graph.get(vertex, ())
        if not legs:
            return fw.DELIVER, None, [], []
        return (
            fw.TRANSMIT,
            None,
            [
                flows._Edge(
                    e, peer, fraction, blocked, successor.frame_size(), successor
                )
                for e, peer, successor, fraction, blocked in legs
            ],
            [],
        )

    return step


def _revisit_graph(edges, *, same_da=False):
    first = _outer(100, (200,))
    second = _outer(100 if same_da else 200, (300,))
    inner, one = _plain(), Fraction(1)
    return {
        ('R1', inner): [(edges[0], 'R2', first, one, None)],
        ('R2', first): [(edges[0] ^ 1, 'R1', second, one, None)],
        ('R1', second): [(edges[0], 'R2', inner, one, None)],
        ('R2', inner): [(edges[1], 'R3', inner, one, None)],
        ('R3', inner): [(edges[2], 'R4', inner, one, None)],
    }


@pytest.mark.parametrize('entries,outer_wire', [((), 107.4e6), ((4,), 109.8e6)])
def test_fluid_encap_transit_decap_accounting(monkeypatch, entries, outer_wire):
    net, edges = _chain()
    net.add_demand('d', 'R1', '10.0.0.4', 100e6)
    report = _place(net, monkeypatch, _tunnel(entries))
    assert [report.wire_offered[e] for e in edges] == pytest.approx(
        [outer_wire, outer_wire, 103.4e6]
    )
    assert [report.wire_carried[e] for e in edges] == pytest.approx(
        [outer_wire, outer_wire, 103.4e6]
    )
    assert [report.carried[e] for e in edges] == [100e6] * 3
    assert report.delivered_total == 100e6
    assert not report.dropped_by_reason


@pytest.mark.parametrize('same_da', [False, True])
def test_repeated_device_and_physical_edge_are_separate_legs(monkeypatch, same_da):
    net, edges = _chain()
    net.add_demand('d', 'R1', '10.0.0.4', 100e6)
    visited = []
    report = _place(
        net, monkeypatch, _graph_step(_revisit_graph(edges, same_da=same_da), visited)
    )
    assert report.delivered_total == 100e6
    assert not report.dropped_by_reason
    assert report.wire_offered[edges[0]] == pytest.approx(109.8e6 + 103.4e6)
    assert report.wire_carried[edges[0]] == report.wire_offered[edges[0]]
    assert report.wire_carried[edges[0] ^ 1] == pytest.approx(109.8e6)
    assert report.carried[edges[0]] == 200e6
    assert dict(report.demands['d'].edges)[edges[0]] == 200e6
    result = next(iter(report.classes.values()))
    assert result.visited == ('R1', 'R2', 'R3', 'R4')
    assert sorted(report.deps) == list(result.visited)
    assert len(visited) == 6
    assert [t.frame_size for t in result.transmissions] == [
        1098,
        1098,
        1034,
        1034,
        1034,
    ]


def test_loop_cut_uses_vertices_and_preserves_exit(monkeypatch):
    net, edges = _chain()
    first, cyclic, inner = _outer(1, (2,)), _outer(2, (1,)), _plain()
    one, half = Fraction(1), Fraction(1, 2)
    graph = {
        ('R1', inner): [(edges[0], 'R2', first, one, None)],
        ('R2', first): [(edges[0] ^ 1, 'R1', cyclic, one, None)],
        ('R1', cyclic): [
            (edges[0], 'R2', cyclic, half, None),
            (edges[0], 'R2', inner, half, None),
        ],
        ('R2', cyclic): [(edges[0] ^ 1, 'R1', cyclic, one, None)],
        ('R2', inner): [(edges[1], 'R3', inner, one, None)],
        ('R3', inner): [(edges[2], 'R4', inner, one, None)],
    }
    net.add_demand('d', 'R1', '10.0.0.4', 100e6)
    report = _place(net, monkeypatch, _graph_step(graph))
    assert report.delivered_total == 50e6
    assert dict(report.dropped_by_reason) == {fw.LOOP: 50e6}
    # The cyclic half crosses the return leg once before repeating its state.
    assert report.wire_carried[edges[0] ^ 1] == pytest.approx(109.8e6 + 54.9e6)
    assert report.wire_carried[edges[0]] == pytest.approx(109.8e6 + 54.9e6 + 51.7e6)
    assert report.wire_offered[edges[0]] == pytest.approx(109.8e6 + 54.9e6 + 51.7e6)


@pytest.mark.parametrize(
    'device,mtu,delivered',
    [
        ('R1', 1060, 0),
        ('R2', 1083, 0),
        ('R2', 1084, 100e6),
        ('R3', 1020, 100e6),
        ('R3', 1019, 0),
    ],
)
def test_mtu_uses_that_hops_ip_stack(monkeypatch, device, mtu, delivered):
    net, edges = _chain()
    peer = f'R{int(device[1:]) + 1}'
    net.device(device).interface(peer).configure(mtu=mtu)
    net.add_demand('d', 'R1', '10.0.0.4', 100e6)
    net.converge()
    report = _place(net, monkeypatch, _tunnel((4,)))
    assert report.delivered_total == delivered
    if not delivered:
        assert report.demands['d'].drops == ((fw.MTU_EXCEEDED, device, 100e6),)
        stopped = int(device[1:]) - 1
        assert report.offered[edges[stopped]] == 0
        if stopped:
            assert report.wire_carried[edges[stopped - 1]] == pytest.approx(109.8e6)


@pytest.mark.parametrize('payload_size, expected_calls', [(9000, [2]), (1000, [])])
def test_native_replay_can_include_a_terminal_srh_drop(
    monkeypatch, payload_size, expected_calls
):
    native = flows._native_replay()
    if native is None:
        pytest.skip('installed forwarding replay requires a recent Core')
    replay, convergence_error = native
    calls = []

    def track(capacities, programs, demands):
        calls.append(len(demands))
        return replay(capacities, programs, demands)

    net, edges = _chain()
    address = '2001:db8::4'
    dest = to_int(address)[0]
    template = PacketTemplate(
        6,
        1,
        dest,
        srh=SRH((dest,), 0, 0),
        inner=PacketTemplate(4, 1, 2, payload_size=payload_size),
    )
    net.add_demand('outer', 'R1', address, 2_000_000_001, template=template)
    net.add_demand('plain', 'R1', '10.0.0.4', 1_000_000_005)

    monkeypatch.setattr(flows, '_native_replay', lambda: (track, convergence_error))
    report = flows.derive_placement(net.state).placement
    assert calls == expected_calls
    monkeypatch.setattr(flows, '_native_replay', lambda: None)
    reference = flows.derive_placement(net.state).placement
    assert report.demands == reference.demands
    assert [report.wire_carried[edge] for edge in edges] == [
        reference.wire_carried[edge] for edge in edges
    ]
    if expected_calls:
        assert report.demands['outer'].drops == (
            (fw.MTU_EXCEEDED, 'R1', 2_000_000_001),
        )


def test_class_keys_and_frame_sizes():
    demand = flows.Demand('d', 'R1', 9, 4, 1)
    assert demand.class_key == (4, 9, 0, 1000)
    assert replace(demand, dscp=1).class_key != demand.class_key
    assert replace(demand, payload_size=2000).class_key != demand.class_key
    a = replace(demand, steer=PolicyRef(1, 2))
    b = replace(demand, steer=PolicyRef(1, 3))
    assert a.class_key != b.class_key != demand.class_key
    assert len(sorted([a.class_key, b.class_key, demand.class_key])) == 3
    assert _plain().frame_size() == 1034
    assert _plain(6, '2001:db8::4').frame_size() == 1054
    assert _outer(1).frame_size() == 1074
    assert _outer(1, (2,)).frame_size() == 1098


@pytest.mark.parametrize('mode', [flows.FLUID, flows.HASH])
def test_template_controls_actual_destination_family_and_payload(mode):
    net, edges = _chain()
    template = PacketTemplate(
        6, to_int('2001:db8::1')[0], to_int('2001:db8::4')[0], payload_size=1200
    )
    net.add_demand('d', 'R1', '10.9.9.9', 100e6, template=template, mode=mode)
    report = net.place()
    assert report.delivered_total == 100e6
    assert [report.wire_carried[e] for e in edges] == pytest.approx(
        [100e6 * 1254 / 1200] * 3
    )


@pytest.mark.parametrize('mode', [flows.FLUID, flows.HASH])
def test_missing_policy_steering_never_silently_falls_through(mode):
    net, edges = _chain()
    net.add_demand('d', 'R1', '10.0.0.4', 100e6, mode=mode, steer=PolicyRef(1, 2))
    report = net.place()
    assert report.delivered_total == 0
    assert dict(report.dropped_by_reason) == {fw.POLICY_DOWN: 100e6}
    assert report.offered[edges[0]] == 0


@pytest.mark.parametrize('clipped', [False, True])
@pytest.mark.parametrize('rate', [100e6, 1e-10])
def test_hash_clips_per_hop_and_sums_repeated_edge(monkeypatch, clipped, rate):
    net, edges = _chain()
    demand = flows.Demand('d', 'R1', 4, 4, rate, mode=flows.HASH, flows=2)

    def step(device, packet, *args, **_context):
        if device == 'R1' and not isinstance(packet, IPv6Packet):
            packet = IPv6Packet(1, 2, 43, srh=SRH((3,), 0, 0), payload=packet)
            return fw.StepResult(
                fw.TRANSMIT, edge_id=edges[0], peer=('R2', 'in'), packet=packet
            )
        if device == 'R2' and isinstance(packet, IPv6Packet):
            return fw.StepResult(
                fw.TRANSMIT, edge_id=edges[0] ^ 1, peer=('R1', 'in'), packet=packet
            )
        if device == 'R1':
            return fw.StepResult(
                fw.TRANSMIT, edge_id=edges[0], peer=('R2', 'in'), packet=packet.payload
            )
        return fw.StepResult(fw.DELIVER, packet=packet)

    monkeypatch.setattr(fw, 'forward_ip', step)
    monkeypatch.setattr(
        fw, 'receive_frame', lambda d, _i, f, **_context: step(d, f.payload)
    )
    residual = [1e9] * (max(edges) + 2) if clipped else None
    if residual is not None:
        # Each microflow consumes this shared residual in its entire leg order.
        residual[edges[0]] = rate * 1.5  # Three half-rate payload transmissions fit.
    wire = ({}, {})
    offered, carried, delivered, drops = flows.walk_hash(
        net.state, demand, lambda d: d, residual=residual, wire=wire
    )
    assert sum(drops.values()) + delivered == pytest.approx(rate, rel=1e-12, abs=0)
    if not clipped:
        assert offered[edges[0]] == carried[edges[0]] == 2 * rate
        assert wire[0][edges[0]] == pytest.approx(rate * 2.132, rel=1e-12, abs=0)
        assert wire[1][edges[0]] == wire[0][edges[0]]
    else:
        assert wire[1][edges[0]] == pytest.approx(rate * 1.615, rel=1e-12, abs=0)
        assert delivered == pytest.approx(rate / 2, rel=1e-12, abs=0)
        assert residual[edges[0]] == 0


def test_encapsulated_physical_failure_offers_full_stack(monkeypatch):
    net, edges = _chain()
    net.add_demand('d', 'R1', '10.0.0.4', 100e6)
    net.links[next(iter(net.links))].fail()
    report = _place(net, monkeypatch, _tunnel((4,)))
    assert report.wire_offered[edges[0]] == pytest.approx(109.8e6)
    assert report.offered[edges[0]] == 100e6
    assert report.carried[edges[0]] == 0
    assert dict(report.dropped_by_reason) == {fw.LINK_DOWN: 100e6}


def test_multi_source_wire_attribution_when_one_source_drops(monkeypatch):
    net, edges = _chain()
    net.add_demand('head', 'R1', '10.0.0.4', 100e6)
    net.add_demand('tail', 'R3', '10.0.0.4', 200e6)
    net.device('R2').interface('R3').configure(mtu=1083)
    report = _place(net, monkeypatch, _tunnel((4,)))
    assert report.demands['head'].delivered == 0
    assert report.demands['tail'].delivered == 200e6
    assert report.wire_carried[edges[0]] == pytest.approx(109.8e6)
    assert report.wire_carried[edges[2]] == pytest.approx(206.8e6)
    assert next(iter(report.classes.values())).per_source


def test_invalid_template_payload_rejected():
    with pytest.raises(ValueError, match='template needs payload_size'):
        flows.Demand(
            'd', 'R1', 4, 4, 100e6, template=PacketTemplate(4, 1, 4, payload_size=0)
        )


def test_lossy_report_repeated_edge_uses_payload_capacity(monkeypatch):
    net, edges = _chain()
    for device, peer in [('R1', 'R2'), ('R2', 'R1')]:
        net.device(device).interface(peer).configure(speed=150e6)
    net.add_demand('d', 'R1', '10.0.0.4', 100e6)
    net.converge()
    report = _place(net, monkeypatch, _graph_step(_revisit_graph(edges)))
    # Payload capacity fits 100 Mb/s encapsulated and 50 Mb/s plain payload.
    assert report.carried[edges[0]] == pytest.approx(150e6)
    assert report.wire_carried[edges[0]] == pytest.approx(161.5e6)
    assert report.offered[edges[0]] == pytest.approx(200e6)
    assert report.wire_offered[edges[0]] == pytest.approx(213.2e6)
    assert report.delivered_total == pytest.approx(50e6)
    assert report.carried[edges[1]] == pytest.approx(50e6)
    assert report.wire_carried[edges[1]] == pytest.approx(51.7e6)
    assert report.dropped_by_reason[fw.CONGESTION] == pytest.approx(50e6)


def test_a_decapsulated_packet_back_at_its_encapsulation_closes_the_loop(monkeypatch):
    net, edges = _chain()
    outer, inner, one = _outer(1), _plain(), Fraction(1)
    graph = {
        ('R1', inner): [(edges[0], 'R2', outer, one, None)],
        ('R2', outer): [(edges[0] ^ 1, 'R1', inner, one, None)],
    }
    net.add_demand('d', 'R1', '10.0.0.4', 100e6)
    report = _place(net, monkeypatch, _graph_step(graph))
    # The direction that closes the loop is charged before the loss.
    assert report.wire_carried[edges[0]] == pytest.approx(107.4e6)
    assert report.wire_offered[edges[0] ^ 1] == pytest.approx(103.4e6)
    assert report.carried[edges[0] ^ 1] == 100e6
    assert report.dropped[edges[0] ^ 1] == 100e6
    assert report.delivered_total == 0
    assert dict(report.dropped_by_reason) == {fw.LOOP: 100e6}
