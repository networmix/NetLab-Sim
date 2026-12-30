"""BGP in model time questions, from the document to the attached answer.

Times are in milliseconds. A port notices a failure in 20, a decision and an SPF
run take 10, a new forwarding table takes 50 and a link passes a message in 1.
Every interval of every run also balances the traffic of each router.
"""

import os
import re
from pathlib import Path

import pytest

if os.environ.get('NETLAB_SIM_REQUIRE_MODEL'):
    import netlab_model as n
else:
    n = pytest.importorskip('netlab_model')

from netlab_sim import frontend  # noqa: E402
from tests.adapters.test_model_frontend import (  # noqa: E402
    answer_replay,
    requires_netgraph,
)
from tests.adapters.test_time_loss_series import balance_errors, located  # noqa: E402
from tests.agents.test_bgp import BACKBONE, FABRIC, SITES, UNEQUAL, Net  # noqa: E402

# Behind E2 the way to X is two ASes longer.
FAR = BACKBONE.but(
    {'Y': 65200, 'D': 65300}, dict.fromkeys(('E2-Y', 'Y-D', 'D-X')), without=['E2-X']
)
# S reaches X through either of two ASes.
PLANES = Net(
    {'S': 65010, 'R1': 65001, 'E1': 65001, 'R2': 65002, 'E2': 65002, 'X': 65100},
    {'R1-E1': 10, 'R2-E2': 10} | dict.fromkeys(('S-R1', 'S-R2', 'E1-X', 'E2-X')),
    ('S', 'X'),
)

EXITS = Net(
    {'R': 65000, 'E1': 65000, 'E2': 65000, 'X': 65100},
    {'R-E1': 10, 'R-E2': 10, 'E1-X': None, 'E2-X': None},
    ('R', 'X'),
)


def document(net, outages=(), drains=(), *, nodes=(), links=(), copies=1, **settings):
    """``outages`` gives a start or a (start, end) for a router or a link."""
    settings = {'decision_delay': 10, 'multipath': True, 'horizon': 1000, **settings}
    inside = any(net.links.values())
    elements = {**dict.fromkeys(net.asn, 'nodes'), **dict.fromkeys(net.links, 'links')}
    source, destination = net.demand
    soft = {'as_path_prepend': copies, **({'metric': 1000} if inside else {})}
    timers = {'detection_time': 20, 'fib_update_time': 50, 'local_repair': True}
    igp = {'igp': 'shortest_paths'} if inside else {}
    return {
        'units': {'rate': 'Gb/s', 'time': 'ms', 'resolution': 1},
        'network': {
            'nodes': {
                name: {'asn': asn, **timers, **dict(nodes).get(name, {})}
                for name, asn in net.asn.items()
            },
            'links': {
                name: {'ends': name.split('-')[:2], 'capacity': 100, 'delay': 1}
                | ({} if metric is None else {'metric': metric})
                | dict(links).get(name, {})
                for name, metric in net.links.items()
            },
        },
        'domains': {
            'net': {
                'nodes': '**',
                'decision_delay': settings['decision_delay'],
                **({'spf_delay': 10} if inside else {}),
                'forwarding': {
                    'routing': 'bgp',
                    'admission': 'none',
                    'multipath': settings['multipath'],
                    **igp,
                },
                'drain': {'soft': soft},
            }
        },
        'demands': {'d': {'source': source, 'destination': destination, 'rate': 80}},
        'failures': {
            name: {kind: name, 'effect': 'down'} for name, kind in elements.items()
        },
        'maintenance': {
            f'work-{name}': {
                'select': {elements[name]: name},
                'phases': [{'drain': 'soft'}],
                'duration': 600,
                'order': [],
            }
            for name in drains
        },
        'questions': {
            'time': {
                'type': 'loss_over_time',
                'demands': '**',
                'horizon': settings['horizon'],
                'maintenance': [f'work-{name}' for name in drains],
                'outages': [
                    {'failures': name, 'start': when}
                    if isinstance(when, int)
                    else {'failures': name, 'start': when[0], 'end': when[1]}
                    for name, when in dict(outages).items()
                ],
            },
            'replay': {
                'type': 'placement',
                'demands': '**',
                'forwarding': {'table': 'snapshot'},
            },
        },
    }


@pytest.fixture(autouse=True)
def balance(monkeypatch):
    """Traffic that enters a router leaves it, ends there or is lost there."""
    original = frontend.loss_units

    def witness(model, edges, report):
        losses = original(model, edges, report)
        assert not any(balance_errors(model, edges, report, losses).values())
        return losses

    monkeypatch.setattr(frontend, 'loss_units', witness)


def solve(doc, *, tables_at=(), **options):
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    outputs = frontend.Outputs(delivery=True, loads=True, tables_at=tables_at)
    result = frontend.run(request, outputs=outputs, **options)
    (study,) = n.attach(model, request, result).studies
    return study


def losses(study):
    """Loss in total and as ``(start, end, cause)`` of the last run."""
    run, spans = study.runs[-1], []
    for row in run.delivery:
        start, end = row['interval']
        for cause in row['loss']:
            if spans and spans[-1][1:] == (start, cause):
                start = spans.pop()[0]
            spans.append((start, end, cause))
    return sum(row['volume'] for row in run.loss), spans


def test_short_stop_does_not_reset_bgp_on_detection_of_an_older_cut():
    net = Net(
        {'A': 1, 'B': 2, 'C': 3}, dict.fromkeys(('A-B', 'A-C', 'B-C')), ('A', 'B')
    )
    doc = document(
        net,
        outages={'A-C': 10, 'A': (20, 30)},
        nodes={'B': {'detection_time': 500}, 'C': {'detection_time': 15}},
    )
    assert losses(solve(doc)) == (0, [])


def test_bgp_sessions_keep_the_link_repair_that_restarted_them():
    net = Net({'A': 1, 'B': 2}, {'A-B': None}, ('A', 'B'))
    model = n.build_model(document(net, {'A-B': (10, 200)}))
    request = n.ask(model, 'time')
    result = frontend.run(
        request, outputs=frontend.Outputs(recovery=True, delivery=True)
    )
    (timed,) = n.attach(model, request, result).studies[0].runs
    repair = next(
        i for i, event in enumerate(timed.events) if event['kind'] == 'outage_end'
    )
    assert timed.events[repair]['element']['link'] == 'A-B'
    assert timed.recovery is not None
    steps = timed.recovery['steps']
    opener, first, second = [
        step
        for step in steps
        if step['kind'] == 'bgp_decision' and step['start'] >= 200
    ]
    assert (first['node'], first['start'], first['end'], first.get('event')) == (
        'B',
        211,
        221,
        repair,
    )
    assert (second['node'], second['start'], second['end'], second.get('event')) == (
        'A',
        222,
        232,
        repair,
    )
    session = steps[first['after']]
    assert (
        session['kind'],
        session['start'],
        session['end'],
        session.get('event'),
    ) == ('session', 210, 211, repair)
    assert steps[session['after']] == opener


S2, E1 = {'S2': 600}, {'E1': 300}
CASES = {
    'link': (
        FABRIC,
        {'L1-S1': 0},
        (),
        {},
        3640,
        [(0, 80, 'down'), (80, 91, 'no_route')],
    ),
    'near link': (FABRIC, {'L2-S1': 0}, (), {}, 800, [(0, 20, 'down')]),
    'router': (FABRIC, {'S1': 0}, (), {}, 800, [(0, 20, 'down')]),
    'both ways': (
        FABRIC,
        {'L1-S1': 0, 'L2-S2': 0},
        (),
        {},
        80000,
        [(0, 80, 'down'), (80, 1000, 'no_route')],
    ),
    'one path': (
        FABRIC,
        {'L1-S1': 0},
        (),
        {'multipath': False},
        7280,
        [(0, 80, 'down'), (80, 91, 'no_route')],
    ),
    # R has equal ways to both exits and takes the first one in the document.
    'one of two exits': (
        EXITS,
        {'E1-X': 0},
        (),
        {'multipath': False},
        7280,
        [(0, 80, 'down'), (80, 91, 'loop')],
    ),
    # Traffic crosses one of the two links to spine 1 until its port notices.
    'parallel links': (
        FABRIC.but(links={'L1-S1-2': None}),
        {'L1-S1': 0},
        (),
        {},
        400,
        [(0, 20, 'down')],
    ),
    'repair and second cut': (
        FABRIC,
        {'L1-S1': (0, 300), 'L1-S2': 600},
        (),
        {},
        7280,
        [(0, 80, 'down'), (80, 91, 'no_route')]
        + [(600, 680, 'down'), (680, 691, 'no_route')],
    ),
    'core link': (BACKBONE, {'P1-E1': 0}, (), {}, 6400, [(0, 80, 'down')]),
    'exit router': (BACKBONE, {'E1': 0}, (), {}, 6400, [(0, 80, 'down')]),
    'exit link': (
        BACKBONE,
        {'E1-X': 0},
        (),
        {},
        7280,
        [(0, 80, 'down'), (80, 91, 'loop')],
    ),
    'slower decision': (
        BACKBONE,
        {'E1-X': 0},
        (),
        {'decision_delay': 50},
        13680,
        [(0, 120, 'down'), (120, 171, 'loop')],
    ),
    # The UPDATE leaves E1, so it takes the delays from E1.
    'slow way back': (
        BACKBONE,
        {'E1-X': 0},
        (),
        {
            'links': {
                'P1-E1': {'delay': {'E1': 1, 'P1': 15}},
                'P2-E1': {'delay': {'E1': 1, 'P2': 15}},
            }
        },
        7280,
        [(0, 80, 'down'), (80, 91, 'loop')],
    ),
    # Nobody noticed that spine 1 was off: it has its table and its sessions.
    'router soon back': (
        FABRIC,
        {'S1': (0, 10), 'S2': 11},
        (),
        {},
        1200,
        [(0, 10, 'down'), (11, 31, 'down')],
    ),
    'router back': (
        FABRIC,
        {'S1': (0, 300), **S2},
        (),
        {},
        1600,
        [(0, 20, 'down'), (600, 620, 'down')],
    ),
    'drained spine': (FABRIC, {'S1': 300}, ['S1'], {}, 0, []),
    'drained fabric link': (FABRIC, {'L1-S1': 300}, ['L1-S1'], {}, 0, []),
    'drained exit': (BACKBONE, E1, ['E1'], {}, 0, []),
    # E1 comes back while it is drained, so nothing moves to it.
    'drained shorter exit back': (UNEQUAL, {'E1': (300, 500)}, ['E1'], {}, 0, []),
    'drained exit link': (
        BACKBONE,
        {'E1-X': 300},
        ['E1-X'],
        {},
        880,
        [(71, 82, 'loop')],
    ),
    # One extra AS does not outweigh a way that is two ASes longer.
    'drained far exit, one copy': (FAR, E1, ['E1'], {}, 6400, [(300, 380, 'down')]),
    'drained far exit, two copies': (
        FAR,
        E1,
        ['E1'],
        {'copies': 2},
        840,
        [(60, 81, 'loop')],
    ),
    'drained plane': (PLANES, E1, ['E1'], {}, 0, []),
    # Two paths tie and R tells S of the one through the AS of S.
    'drained tie': (SITES, {}, ['E1'], {'horizon': 200}, 8640, [(92, 200, 'no_route')]),
}


@pytest.mark.parametrize('name', CASES)
def test_loss(name):
    net, outages, drains, settings, total, spans = CASES[name]
    study = solve(document(net, outages, drains, **settings))
    assert study.runs[-1].run['status'] == 'converged'
    assert losses(study) == (total, spans)


@pytest.mark.parametrize(
    ('own', 'lost'),
    [([], 0), (['E1'], 0), (['R1'], 80), (['R1', 'R2'], 80)],
)
def test_an_as_with_its_own_routes_only_carries_no_transit(own, lost):
    # The way through R2 is cut. What E1 tells X does not matter for S to X.
    nodes = {name: {'ebgp_export': 'own'} for name in own}
    doc = document(PLANES, {'R2-E2': 100}, nodes=nodes)
    # The routers of the AS itself stay reachable from outside.
    doc['demands']['near'] = {'source': 'S', 'destination': 'E1', 'rate': 10}
    study = solve(doc)
    last = {row['leaf']['demand']: row for row in study.runs[-1].delivery}
    assert sum(last['d']['loss'].values()) == lost
    assert not last['near']['loss']


def test_places_of_loss():
    study = solve(document(BACKBONE, {'E1-X': 0}))
    assert located(study) == {
        ('out', ('E1-X', 'E1', 'X'), 'down', 0): ((0, 80, 80),),
        # E1 sends traffic to E2 by way of P2, which still sends it to E1.
        ('in', ('P2-E1', 'P2', 'E1'), 'loop', 0): ((80, 91, 80),),
    }


def test_drains_of_a_router_and_its_link_add_up(monkeypatch):
    sims = []

    class Recorded(frontend.Simulation):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            sims.append(self)

    monkeypatch.setattr(frontend, 'Simulation', Recorded)
    solve(document(FABRIC, drains=['S1', 'L1-S1'], copies=2, horizon=100))
    copies = {}
    for name, device in sims[-1].state.devices.items():
        for peer, session in device.agents['bgp'].state.sessions.items():
            (path,) = {
                path.as_path
                for (address, _), path in session.sent.items()
                if len(set(path.as_path)) == 1
            }
            copies.setdefault(len(path), []).append((name, peer))
    # The spine adds 2 for itself and 2 on the drained link. Leaf 1 adds 2 there.
    assert {size: len(ends) for size, ends in copies.items()} == {1: 8, 3: 3, 5: 1}


def test_run_waits_for_bgp_before_time_zero():
    slow = document(FABRIC, {'L1-S1': 0}, decision_delay=4_000_000)
    for run in solve(slow).runs:
        assert run.run['status'] == 'incomplete_baseline'
        assert run.covered == (0, 0)


# With 200 between routers the tables are ready long before the news arrives.
@pytest.mark.parametrize(
    'outage, horizon',
    [(960, 1000), (0, 150), ((0, 300), 450)],
    ids=['decision', 'message', 'opening'],
)
def test_pending_bgp_work_prevents_convergence(outage, horizon):
    slow = {name: {'delay': 200} for name in FABRIC.links}
    doc = document(FABRIC, {'L1-S1': outage}, links=slow, horizon=horizon)
    assert solve(doc).runs[-1].run['status'] == 'deadline_exceeded'


def test_warm_up_does_not_use_the_event_budget():
    doc = document(FABRIC)
    assert solve(doc, event_budget=1).runs[-1].run['status'] == 'converged'
    # The cut takes fewer events than the warm-up before it.
    cut = document(FABRIC, {'L1-S1': 0})
    assert solve(cut, event_budget=40).runs[-1].run['status'] == 'converged'
    assert solve(cut, event_budget=1).runs[-1].run['status'] == 'budget_exceeded'


@requires_netgraph
def test_captured_table_replays():
    doc = document(FABRIC, {'L1-S1': 0})
    study = solve(doc, tables_at=(50, 85, 500))
    model = n.build_model(doc)
    for capture, delivered in zip(study.runs[-1].tables_at, (40, 40, 80), strict=True):
        results = n.build_results(
            {'results': {'snapshot': study.records[capture['table']]}}
        )
        request = n.ask(model, 'replay', results=results)
        (replayed,) = answer_replay(model, request).studies
        assert list(replayed.value('delivered', 0)) == [delivered]


@pytest.mark.parametrize('igp', ['shortest_paths', 'open_r'])
@pytest.mark.parametrize('wire', ['R-E1', 'E1-X'])
def test_one_way_link_is_refused(igp, wire):
    a, b = wire.split('-')
    doc = document(EXITS, links={wire: {'capacity': {a: 100, b: 0}}})
    doc['domains']['net']['forwarding']['igp'] = igp
    with pytest.raises(
        n.Refused, match='give the link capacity in both directions'
    ) as found:
        solve(doc)
    assert found.value.refusals[0].places[0].key_path == (
        'network',
        'links',
        wire,
        'capacity',
    )


@pytest.mark.parametrize('igp', ['shortest_paths', 'open_r'])
def test_directional_down_refusal_explains_how_to_model_the_outage(igp):
    doc = document(EXITS, {'R-E1': 100})
    doc['domains']['net']['forwarding']['igp'] = igp
    doc['failures']['R-E1']['from'] = 'E1'
    with pytest.raises(
        n.Refused, match='select the whole link for a carrier outage'
    ) as found:
        solve(doc)
    assert found.value.refusals[0].places[0].key_path == ('network', 'links', 'R-E1')


def test_reference_example(tmp_path, monkeypatch, capsys):
    text = (Path(__file__).resolve().parents[2] / 'docs/reference.md').read_text(
        encoding='utf-8'
    )
    section = text[text.index('### BGP in a model') :]
    (example, *_) = re.findall(r'^```yaml\n(.*?)^```$', section, re.M | re.S)
    (path := tmp_path / 'fabric.yaml').write_text(example, encoding='utf-8')
    model = n.read_model(path)
    answers = {}
    for question in model.questions.addresses:
        request = n.ask(model, question)
        result = frontend.run(request, outputs=frontend.Outputs(delivery=True))
        (study,) = n.attach(model, request, result).studies
        answers[question] = losses(study)
    assert answers == {
        'cut': (3640, [(0, 80, 'down'), (80, 91, 'no_route')]),
        'drained': (0, []),
    }


@pytest.mark.parametrize('detect', [5, 10, 11, 15, 20, 21, 50])
@pytest.mark.parametrize('local_news', [False, True])
def test_direct_peer_loss_enters_an_open_fib_window_during_spf(detect, local_news):
    # N loses the IGP route to Y at 50. Its FIB window closes at 100.
    # N sees P fail at 80. The SPF started by B (or Z) must not hide that.
    routers = {'N': 1, 'Y': 1, 'P': 2, 'Q': 2, 'B': 2}
    links = {'N-Y': 1, 'P-B': 1, 'Q-B': 1, 'N-P': None, 'N-Q': None}
    outages = {'Y': 0, 'P': 60}
    if local_news:
        routers.update(M=1, Z=1)
        links.update({'N-Z': 1, 'M-Z': 1})
        outages['M-Z'] = 60
    net = Net(routers, links, ('N', 'B'))
    doc = document(
        net, outages, decision_delay=200, nodes={'B': {'detection_time': detect}}
    )
    doc['domains']['net']['spf_delay'] = 30
    for node in doc['network']['nodes'].values():
        node['local_repair'] = False
    assert losses(solve(doc)) == (40 * 40, [(60, 100, 'down')])


def test_internal_port_opens_one_fib_window_with_its_spf_table():
    net = Net(
        {'N': 1, 'P': 1, 'Q': 1, 'B': 2},
        {'N-P': 1, 'N-Q': 2, 'P-B': None, 'Q-B': None},
        ('N', 'B'),
    )
    doc = document(net, {'N-P': 0}, nodes={'N': {'local_repair': False}})
    doc['domains']['net']['spf_delay'] = 30
    # The internal port waits for SPF at 50. No separate window at 20.
    assert losses(solve(doc)) == (80 * 100, [(0, 100, 'down')])


@pytest.mark.parametrize('destination', ['X', 'A'])
def test_external_restart_is_independent_of_generated_addresses(destination):
    net = Net(
        {'R': 65000, 'E1': 65000, 'E2': 65000, destination: 65100},
        {'R-E1': 10, 'R-E2': 10, f'E1-{destination}': None, f'E2-{destination}': None},
        ('R', destination),
    )
    doc = document(net, outages={destination: (0, 500)})
    doc['domains']['net']['forwarding']['igp'] = 'open_r'
    # The destination opens at 500 and advertises at 511. The exits
    # advertise at 522. R decides at 533 and installs at 583.
    assert losses(solve(doc)) == (80 * 83, [(500, 583, 'no_route')])


@pytest.mark.parametrize('asn', [64512, 65100])
@pytest.mark.parametrize('delay, installed', [(10, 86), (200, 477), (1000, 2077)])
def test_spine_opens_on_restart_regardless_of_asn(asn, delay, installed):
    net = FABRIC.but({'S1': asn, 'S2': asn})
    doc = document(net, {'S1': (0, 25), 'S2': 26}, decision_delay=delay, horizon=6000)
    # S1 opens at 25. For delay 10 it gets the leaves' tables at 31,
    # decides at 36 and installs at 86. For 200 it sends at 226, the leaf
    # decides at 427 and installs at 477. The same two decisions cost
    # another 1600 ms for delay 1000.
    study = solve(doc)
    assert study.runs[-1].run['status'] == 'converged'
    assert losses(study) == (
        40 * 21 + 80 * (installed - 26),
        [
            (0, 20, 'down'),
            (25, 26, 'no_route'),
            (26, 46, 'down'),
            (26, installed, 'no_route'),
        ],
    )


@pytest.mark.parametrize('router', ['B', 'Z'])
@pytest.mark.parametrize(
    'delay, down, installed', [(10, 80, 643), (200, 270, 951), (1000, 500, 2551)]
)
def test_internal_restart_is_independent_of_loopback_order(
    router, delay, down, installed
):
    net = Net(
        {'M': 1, router: 1, 'X': 2, 'S': 3},
        {f'M-{router}': 1, 'M-X': None, f'S-{router}': None},
        ('S', 'X'),
    )
    doc = document(net, {router: (0, 500)}, decision_delay=delay, horizon=6000)
    # At delay 200 the returning router learns X from M and advertises
    # it at 700. S installs the path at 701 + 200 + 50.
    study = solve(doc)
    assert study.runs[-1].run['status'] == 'converged'
    assert losses(study) == (
        80 * installed,
        [(0, down, 'down'), (down, installed, 'no_route')],
    )


def test_the_event_budget_has_one_boundary_with_agents():
    doc = document(FABRIC, {'L1-S1': 0})
    free = solve(doc)
    stops = {}
    for budget in (25, 26, 27):
        study = solve(doc, event_budget=budget)
        stops[budget] = study.runs[-1].run['status'], study.runs[-1].covered
        if budget > 25:
            assert losses(study) == losses(free)
    # The last table, at 91, needs event 26. The timers are cancelled by then.
    assert stops == {
        25: ('budget_exceeded', (0, 91)),
        26: ('converged', (0, 1000)),
        27: ('converged', (0, 1000)),
    }


def test_cancelled_timers_do_not_use_the_event_budget():
    # The repair and the second cut cancel three timers before the last table.
    net, outages, drains, settings, total, spans = CASES['repair and second cut']
    doc = document(net, outages, drains, **settings)
    stops = {}
    for budget in (84, 85, 86):
        study = solve(doc, event_budget=budget)
        stops[budget] = study.runs[-1].run['status'], study.runs[-1].covered
        if budget > 84:
            assert losses(study) == (total, spans)
    assert stops == {
        84: ('budget_exceeded', (0, 691)),
        85: ('converged', (0, 1000)),
        86: ('converged', (0, 1000)),
    }


def test_sessions_and_tables_of_the_warm_up_are_not_part_of_the_answer():
    study = solve(document(FABRIC))
    (row,) = study.runs
    assert losses(study) == (0, [])
    assert row.events == () and row.covered == (0, 1000)
    assert row.convergence == {'stable_from': 0}
    assert {item['interval'] for item in row.delivery} == {(0, 1000)}
