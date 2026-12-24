"""Equivalence oracle for structural changes: FIB and placement fingerprints
on fixed topologies must not move unless a change is meant to alter results."""

from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import asdict
from ipaddress import IPv4Address, IPv6Address, ip_address
from pathlib import Path
from unittest.mock import patch

import pytest

from netlab_sim._base.core import Environment
from netlab_sim._model import forwarding as fw
from netlab_sim._model.contracts import STATIC, NhtKey
from netlab_sim._model.igp import oracle_igp
from netlab_sim._model.network import Network
from netlab_sim._model.packets import IPv4Packet, IPv6Packet
from netlab_sim._model.routing import SRV6_LOCAL_NH, Nexthop, ResolutionPolicy, RibState
from netlab_sim._model.srv6 import END, LocalSid, PolicyRef, SteeringRule
from netlab_sim._runtime import Simulation
from tests.model.clos import build_clos
from tests.model.test_network import build_diamond
from tests.model.test_policies import diamond, policy

# Installed FIBs are unchanged. Whole-unit ties change Clos and ring loads.
EXPECTED = {
    'diamond': 'e9ab519d20540fc110ec13a6df47026fda244ee0803e0e2343b1c2370dd5297d',
    'diamond-fail': 'e818493f1894e836cf411eb64220916c3a4c6647c8f96951474ca25105bb3a63',
    'clos8x4': '5599f5072b6a013bbd6dd9af0ab77876f0b22bf72924de2e561e8a90c4e191c1',
    'clos8x4-fail5': 'a19a34544c9cf647e44be3246bbc50f2ef2bd5fa213fc487e63746a40c27d609',
    'ring64': '65cd4ce39668fe466ae838afcc225a86597bf63f644f044233db1b5de57a0e77',
    'ring64-fail': 'a238f1ef88f3c257c3e586e75b846e3dbb193c16e911205c4789aa03fd767a59',
}


def ring(n: int) -> Network:
    """Ring with chords (degree 4), unnumbered, oracle IGP, eight demands."""
    net = Network()
    devs = [net.add_device(f'r{i:05}') for i in range(n)]
    for i, d in enumerate(devs):
        d.add_loopback(
            'lo', ipv4=[f'10.{(i >> 16) & 255}.{(i >> 8) & 255}.{i & 255}/32']
        )
    step = max(2, int(n**0.5))
    pairs = sorted(
        {
            tuple(sorted((i, (i + off) % n)))
            for i in range(n)
            for off in (1, step)
            if i != (i + off) % n
        }
    )
    for a, b in pairs:
        net.add_p2p(devs[a], f'e{b}', devs[b], f'e{a}', speed=10e9, unnumbered=True)
    net.add_source(oracle_igp)
    for k in range(8):
        i = (k * 7919) % n
        net.add_demand(
            f'd{k}',
            devs[i].name,
            f'10.{((n - 1) >> 16) & 255}.{((n - 1) >> 8) & 255}.{(n - 1) & 255}',
            1e6,
        )
    return net


def _forwarding_and_placement(net: Network) -> list:
    obj = []
    for name, dev in net.state.devices.sorted_items():
        for af, fib in dev.fibs.sorted_items():
            for n_, p_, e in sorted(fib.entries.items(), key=lambda x: (x[1], x[0])):
                g = fib.group(e)
                adj = (
                    tuple((a.interface, a.nexthop, a.weight) for a in g.adjacencies)
                    if g
                    else ()
                )
                obj.append((name, int(af), n_, p_, e.action, adj))
    rep = net.state.placement
    if rep is not None:
        # Include the frame rates with headers in the fingerprint.
        obj.append(
            (
                'placement',
                round(rep.delivered_total, 6),
                [round(x, 6) for x in rep.wire_offered],
                [round(x, 6) for x in rep.wire_carried],
                sorted(rep.dropped_by_reason.items()),
            )
        )
    return obj


def fingerprint(net: Network) -> str:
    return hashlib.sha256(
        json.dumps(_forwarding_and_placement(net), default=str).encode()
    ).hexdigest()


def _legacy_scenarios():
    net, R = build_diamond()
    net.add_demand('d1', 'R1', '10.0.0.4', 100e6)
    net.converge()
    yield 'diamond', net
    net.links['R1:eth1--R2:eth1'].fail()
    net.converge()
    yield 'diamond-fail', net
    net = build_clos(8, 4, 100e9, 1e9, 1)
    net.converge()
    yield 'clos8x4', net
    for lid in sorted(net.links)[:5]:
        net.links[lid].fail()
    net.converge()
    yield 'clos8x4-fail5', net
    net = ring(64)
    net.converge()
    yield 'ring64', net
    net.links[sorted(net.links)[3]].fail()
    net.converge()
    yield 'ring64-fail', net


SNAPSHOTS = Path(__file__).with_name('data') / 'fingerprints.ndjson.gz'


def _prefix(af, net, plen):
    address = IPv4Address(net) if af == 4 else IPv6Address(net)
    return f'IPv{af} {address}/{plen}'


def _snapshot(dev):
    """Key each record by prefix or by the table it describes."""
    records = {}
    for af, rib in dev.node.ribs.sorted_items():
        for net, plen in sorted(rib.all_prefixes()):
            rows = {}
            for row in rib.rows((net, plen)):
                status, reason = dev.route_status(af, row.key)
                key = f'{row.source.name}:{row.source.instance} {row.distinguisher!r}'
                rows[key] = dict(
                    distance=row.distance,
                    metric=row.metric,
                    status=status,
                    reason=reason,
                )
            records[_prefix(af, net, plen)] = {'rows': rows}
    for af, fib in dev.node.fibs.sorted_items():
        for net, plen, entry in sorted(fib.entries.items(), key=lambda row: row[:2]):
            group = fib.group(entry)
            records.setdefault(_prefix(af, net, plen), {})['fib'] = dict(
                action=entry.action,
                contributing=[
                    [n, p, asdict(source), key]
                    for n, p, source, key in entry.contributing
                ],
                adjacencies=[asdict(a) for a in group.adjacencies] if group else [],
                program=asdict(entry.program) if entry.program else None,
                sid=asdict(entry.sid) if entry.sid else None,
            )
        if fib.policy_programs or fib.steering:
            records[f'IPv{af} policy programs'] = dict(
                programs=dict(
                    (str(key), asdict(value))
                    for key, value in fib.policy_programs.sorted_items()
                ),
                steering=[asdict(rule) for rule in fib.steering],
            )
    if dev.node.srv6_policies:
        for key, state in dev.node.srv6_policies.states.sorted_items():
            records[f'policy {key}'] = dict(
                status=state.status,
                active_path=state.active_path,
                active_candidate=state.active_candidate,
                valid_lists=state.valid_lists,
                reasons=state.reasons,
                programming=state.programming,
            )
    if dev.node.nht:
        for key, result in dev.node.nht.registrations.sorted_items():
            client = dev.nht_client(key.owner)
            # Keep igp_loopback even when false so registrations for the
            # same address in the two tracking modes have distinct names.
            label = json.dumps(asdict(key), sort_keys=True)
            records[
                f'NHT {_prefix(key.af, key.address, 32 if key.af == 4 else 128)} {label}'
            ] = dict(
                registered=asdict(result) if result is not None else None,
                prospective=asdict(client.resolve(key)),
                installed=asdict(client.installed(key)),
            )
    return records


def recursive_peer(af, numbered):
    net = Network()
    a, b = [net.add_device(name) for name in 'AB']
    peer, target, bits, addrs = (
        ('10.0.0.2', '10.0.0.3', 32, ('192.0.2.0/31', '192.0.2.1/31'))
        if af == 4
        else (
            '2001:db8::2',
            '2001:db8::3',
            128,
            ('2001:db8:1::/127', '2001:db8:1::1/127'),
        )
    )
    b.add_loopback('lo', **{f'ipv{af}': [f'{peer}/{bits}', f'{target}/{bits}']})
    net.add_p2p(
        a,
        'ab',
        b,
        'ba',
        unnumbered=not numbered,
        **({f'ipv{af}': addrs} if numbered else {}),
    )
    nh = ('ab', addrs[1].split('/')[0]) if numbered else Nexthop.via('ab')
    a.add_route(f'{peer}/{bits}', [nh])
    row = a.add_route(f'{target}/{bits}', [peer])
    key = NhtKey(STATIC, af, int(ip_address(peer)))
    a.nht_client(STATIC).register(key)
    net.add_demand('d', 'A', target, 100)
    net.converge()
    return net, a, peer, target, row, key, nh


def equal_rows(distance, strict, order):
    net, routers = build_diamond()
    a = routers['R1']
    a.configure(resolution_policy=ResolutionPolicy(all_or_nothing=strict))
    rows = {}
    for name in order:
        rows[name] = a.add_route(
            '198.51.100.0/24',
            ['10.99.99.99' if name == 'b' else ('eth3', '10.1.13.1')],
            distance=1 if name == 'b' else distance,
            distinguisher=(name,),
        )
        net.converge()
    return a, rows


def _static_routes(strict, fall, default):
    net, routers = build_diamond()
    a = routers['R1']
    a.configure(
        resolution_policy=ResolutionPolicy(
            all_or_nothing=strict, lpm_fallthrough=fall, resolve_via_default=default
        )
    )
    p = ('Po1', '10.1.12.1')
    e = ('eth3', '10.1.13.1')
    a.add_route('192.0.2.0/24', [p])
    a.add_route('192.0.2.0/25', ['missing'])
    a.add_route('198.51.100.1/32', ['192.0.2.5'])
    a.add_route('198.51.100.1/32', [e], distance=10, distinguisher=(10,))
    a.add_route('198.51.100.2/32', ['10.0.0.3', 'missing'])
    a.add_route('198.51.100.3/32', ['203.0.113.1'])
    a.add_route('0.0.0.0/0', [p])
    a.interface('eth3').configure(forwarding_v6=True)
    a.add_route('2001:db8:1::/64', [e])
    a.add_route('198.51.100.4/32', ['2001:db8:1::1'])
    a.add_route('198.51.100.5/32', ['198.51.100.6', p])
    a.add_route('198.51.100.6/32', ['198.51.100.5', e])
    a.add_route(
        '198.51.100.7/32',
        [
            Nexthop.recursive(0x0A000002, 4, weight=2),
            Nexthop.recursive(0x0A000004, 4, weight=3),
        ],
    )
    for i in range(10):
        a.add_route(f'172.16.0.{i}/32', [p if i == 9 else f'172.16.0.{i + 1}'])
    a.add_route('192.168.0.1/32', ['172.16.0.1', '172.16.0.4'])
    net.converge()
    client = a.nht_client(STATIC)
    for ip in (
        '198.51.100.4',
        '198.51.100.1',
        '172.16.0.0',
        '172.16.0.2',
        '203.0.113.1',
    ):
        client.register(
            NhtKey(STATIC, 4, int(ip_address(ip)), resolve_via_default=default)
        )
    net.converge()
    return _snapshot(a)


def _records():
    for scenario, net in _legacy_scenarios():
        for name in sorted(net.devices):
            for prefix, value in _snapshot(net.device(name)).items():
                yield [scenario, name, prefix, value]
        yield [scenario, '-', 'placement', _forwarding_and_placement(net)[-1]]

    original = RibState.all_prefixes
    for strict, fall, default in [
        (False, True, False),
        (True, True, False),
        (False, False, False),
        (False, True, True),
    ]:
        scenario = f'strict={strict},fall={fall},default={default}'
        value = _static_routes(strict, fall, default)
        with patch.object(RibState, 'all_prefixes', lambda self: original(self)[::-1]):
            assert value == _static_routes(strict, fall, default), scenario
        for prefix, record in value.items():
            yield [scenario, 'R1', prefix, record]

    net, routers = diamond()
    a = routers['R1']
    p = policy(routers, backup=True)
    a.add_route('192.0.2.0/24', [Nexthop(policy=PolicyRef(*p.key))])
    a.policy_client().set_steering([SteeringRule('class', p.key, dscp=10)])
    net.converge()
    for prefix, record in _snapshot(a).items():
        yield ['policy', 'R1', prefix, record]
    net.links['R2:eth3--R4:eth1'].fail()
    net.converge()
    for prefix, record in _snapshot(a).items():
        yield ['backup', 'R1', prefix, record]

    net, routers = build_diamond(fib_update_time=0.5)
    sim = Simulation(Environment(), net)
    a = routers['R1']
    a.nht_client(STATIC).register(NhtKey(STATIC, 4, 0x0A000004))
    sim.run_until(1)
    for prefix, record in _snapshot(a).items():
        yield ['initial', 'R1', prefix, record]
    a.add_route('10.0.0.4/32', [('eth3', '10.1.13.1')])
    sim.settle()
    for prefix, record in _snapshot(a).items():
        yield ['pending', 'R1', prefix, record]
    sim.run_until(1.5)
    for prefix, record in _snapshot(a).items():
        yield ['installed', 'R1', prefix, record]

    for af in (4, 6):
        for numbered in (False, True):
            net, a, *_ = recursive_peer(af, numbered)
            scenario = f'recursive-peer-ipv{af},numbered={numbered}'
            for prefix, record in _snapshot(a).items():
                yield [scenario, a.name, prefix, record]
            yield [scenario, '-', 'placement', _forwarding_and_placement(net)[-1]]
    for distance in (1, 2):
        for strict in (False, True):
            for order in ('bg', 'gb'):
                a, _ = equal_rows(distance, strict, order)
                scenario = (
                    f'equal-rows,distance={distance},strict={strict},order={order}'
                )
                for prefix, record in _snapshot(a).items():
                    yield [scenario, a.name, prefix, record]


def snapshot_lines():
    for record in _records():
        yield json.dumps(record, sort_keys=True, separators=(',', ':'))


def _read_records(lines):
    return {
        (scenario, node, prefix): value
        for scenario, node, prefix, value in map(json.loads, lines)
    }


def _differences(old, new, field='record'):
    if old == new:
        return
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(old.keys() | new.keys()):
            yield from _differences(
                old.get(key, '<absent>'), new.get(key, '<absent>'), f'{field}.{key}'
            )
    elif isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        for index, (before, after) in enumerate(zip(old, new, strict=True)):
            yield from _differences(before, after, f'{field}[{index}]')
    else:
        yield f'{field}: {old!r} -> {new!r}'


def test_fingerprints_are_stable():
    old = _read_records(gzip.decompress(SNAPSHOTS.read_bytes()).decode().splitlines())
    new = _read_records(snapshot_lines())
    differences = [
        f'{scenario} / {node} / {prefix} / {delta}'
        for scenario, node, prefix in sorted(old.keys() | new.keys())
        for delta in _differences(
            old.get((scenario, node, prefix), '<absent>'),
            new.get((scenario, node, prefix), '<absent>'),
        )
    ]
    if differences:
        pytest.fail('\n'.join(differences[:20]) + f'\n{len(differences)} differences')
    assert {name: fingerprint(net) for name, net in _legacy_scenarios()} == EXPECTED


@pytest.mark.parametrize('af,packet_type', [(4, IPv4Packet), (6, IPv6Packet)])
@pytest.mark.parametrize('numbered', [False, True])
def test_recursive_peer_retains_explicit_adjacency(af, packet_type, numbered):
    net, a, peer, target, row, key, nh = recursive_peer(af, numbered)
    peer_address = int(ip_address(peer))
    target_address = int(ip_address(target))
    assert net.trace('A', packet_type(1, peer_address, 17)).outcome == fw.DELIVER
    fib = a.fib(af)
    (direct,) = fib.group(fib.lookup(peer_address)).adjacencies
    assert direct.interface == 'ab'
    assert direct.mac == net.device('B').node.interfaces['ba'].mac
    if not numbered:
        assert direct.nexthop is None

    prospective = a.nht_client(STATIC).resolve(key)
    assert prospective.eligible, prospective
    assert prospective.legs == (direct,)
    assert a.node.nht.registrations[key] == prospective
    assert a.route_status(af, row.key) == ('INSTALLED', None)
    (recursive,) = fib.group(fib.lookup(target_address)).adjacencies
    assert recursive == direct
    trace = net.trace('A', packet_type(1, target_address, 17))
    assert (trace.outcome, trace.path) == (fw.DELIVER, ('A', 'B'))
    assert net.placement.delivered_total == 100

    a.add_route(
        f'{target}/{32 if af == 4 else 128}', [nh], distance=20, distinguisher=(20,)
    )
    net.converge()
    assert net.trace('A', packet_type(1, target_address, 17)).outcome == fw.DELIVER


@pytest.mark.parametrize('distance', [1, 2])
@pytest.mark.parametrize('strict', [False, True])
@pytest.mark.parametrize('order', ['bg', 'gb'])
def test_equal_rows_require_their_own_exit(distance, strict, order):
    a, rows = equal_rows(distance, strict, order)
    assert a.route_status(4, rows['b'].key) == ('NOT_INSTALLED', 'UNRESOLVED')
    entry = a.fib(4).lookup(int(ip_address('198.51.100.1')))
    if strict and distance == 1:
        assert entry is None
        assert a.route_status(4, rows['g'].key) == ('NOT_INSTALLED', 'UNRESOLVED')
    else:
        assert entry.contributing == (rows['g'].key,)
        assert a.route_status(4, rows['g'].key) == ('INSTALLED', None)
        assert [leg.interface for leg in a.fib(4).group(entry).adjacencies] == ['eth3']


def test_partially_resolved_row_contributes_to_its_group():
    net, routers = build_diamond()
    a = routers['R1']
    partial = a.add_route('198.51.100.0/24', ['10.99.99.99', ('eth3', '10.1.13.1')])
    full = a.add_route(
        '198.51.100.0/24', [('eth3', '10.1.13.1')], distinguisher=('full',)
    )
    net.converge()
    fib = a.fib(4)
    entry = fib.lookup(int(ip_address('198.51.100.1')))
    assert entry.contributing == (partial.key, full.key)
    assert a.route_status(4, partial.key) == ('INSTALLED', None)
    assert [(leg.interface, leg.weight) for leg in fib.group(entry).adjacencies] == [
        ('eth3', 1)
    ]


@pytest.mark.parametrize(
    'special,action',
    [
        ('blackhole', fw.DROP_BLACKHOLE),
        ('receive', fw.RECEIVE),
        ('sid', fw.SRV6_LOCAL),
    ],
)
@pytest.mark.parametrize('strict', [False, True])
def test_special_group_requires_each_row_to_have_a_usable_hop(special, action, strict):
    net = Network()
    a, b = net.add_device('A'), net.add_device('B')
    link = net.add_p2p(a, 'ab', b, 'ba', unnumbered=True)
    a.configure(resolution_policy=ResolutionPolicy(all_or_nothing=strict))
    dest = '2001:db8:1::1'
    prefix = f'{dest}/128'
    address = int(ip_address(dest))
    sid = LocalSid(address, 128, END) if special == 'sid' else None
    hop = Nexthop(special=SRV6_LOCAL_NH, behavior=sid) if sid else special
    terminal = a.add_route(prefix, [hop])
    bad = a.add_route(prefix, [dest, 'missing'], distinguisher=('bad',))
    partial = a.add_route(prefix, ['ab', 'missing'], distinguisher=('partial',))
    net.converge()

    def check(contributing):
        fib = a.fib(6)
        entry = fib.lookup(address)
        assert (entry.action, entry.sid, entry.group_id) == (action, sid, None)
        assert entry.contributing == tuple(row.key for row in contributing)
        for row in (terminal, bad, partial):
            expected = (
                ('INSTALLED', None)
                if row in contributing
                else ('NOT_INSTALLED', 'UNRESOLVED')
            )
            assert a.route_status(6, row.key) == expected

    check((terminal, partial))
    key = NhtKey(STATIC, 6, address)
    result = a.nht_client().resolve(key)
    assert (result.eligible, result.reason) == (
        (True, 'COST_UNAVAILABLE') if special == 'receive' else (False, 'UNRESOLVED')
    )
    link.fail()
    net.converge()
    check((terminal,))


@pytest.mark.parametrize('depth,width', [(128, 1), (8, 4)])
def test_nht_stops_at_special_groups(depth, width):
    a = Network().add_device(
        'A', resolution_policy=ResolutionPolicy(max_recursion_depth=depth)
    )
    with a.network.batch():
        for i in range(depth):
            prefix = f'10.0.{i}.1/32' if width == 1 else f'10.0.{i}.0/24'
            a.add_route(prefix, ['blackhole'])
            for j in range(1, width + 1):
                a.add_route(prefix, [f'10.0.{i + 1}.{j}'], distinguisher=(j,))
    address = int(ip_address('10.0.0.1'))
    result = a.nht_client().resolve(NhtKey(STATIC, 4, address))
    assert (result.eligible, result.reason) == (False, 'UNRESOLVED')
    assert result.queries == ((4, address, True),)
    assert result.interfaces == ()


@pytest.mark.parametrize(
    'af,local,peer,absent',
    [
        (4, '192.0.2.1/29', '192.0.2.2/29', '192.0.2.3'),
        (6, '2001:db8::1/125', '2001:db8::2/125', '2001:db8::3'),
    ],
)
def test_connected_recursion_still_looks_up_the_neighbor(af, local, peer, absent):
    net = Network()
    a, b = [net.add_device(name) for name in 'AB']
    net.add_p2p(a, 'ab', b, 'ba', **{f'ipv{af}': (local, peer)})
    net.converge()
    client = a.nht_client(STATIC)
    addr = int(ip_address(peer.split('/')[0]))
    result = client.resolve(NhtKey(STATIC, af, addr))
    assert result.eligible
    (leg,) = result.legs
    assert (leg.interface, leg.nexthop, leg.mac) == (
        'ab',
        addr,
        b.node.interfaces['ba'].mac,
    )
    assert not client.resolve(NhtKey(STATIC, af, int(ip_address(absent)))).eligible
