"""Tunnels and their controller in model time questions.

Times are in milliseconds, volumes in Gb/s x ms. A port notices a failure in 20,
a decision and an SPF run take 10, a new table takes 50. The controller reads
every 30000, and a router has its answer 1000 later. The paths that it answers
with are written below by hand.
"""

import copy
import os
from dataclasses import replace
from fractions import Fraction
from random import Random

import pytest

if os.environ.get('NETLAB_SIM_REQUIRE_MODEL'):
    import netlab_model as n
else:
    n = pytest.importorskip('netlab_model')

from netlab_sim import _tunnels, frontend  # noqa: E402
from netlab_sim._model import srv6  # noqa: E402
from tests.adapters.test_time_loss_series import balance_errors, located  # noqa: E402


@pytest.fixture(autouse=True)
def balance(monkeypatch):
    """Traffic that enters a router leaves it, ends there or is lost there."""
    original = frontend.loss_units

    def witness(model, edges, report):
        losses = original(model, edges, report)
        assert not any(balance_errors(model, edges, report, losses).values())
        return losses

    monkeypatch.setattr(frontend, 'loss_units', witness)


LINKS = {
    'R-P1': (10, 200),
    'R-P2': (10, 200),
    'P1-P2': (5, 200),
    'P1-E1': (5, 35),
    'P2-E1': (9, 200),
    'P2-E2': (15, 200),
    'E1-X': (None, 200),
    'E2-X': (None, 200),
}
MESH = {'routing': 'centralized_te', 'admission': 'none'}
FACTS = {
    'detection_time': 20,
    'fib_update_time': 50,
    'local_repair': True,
    'switchover': False,
}


def document(failure=None, **question):
    """x1 follows the IGP. gold has two tunnels to an egress and bulk one."""
    routers = dict.fromkeys(('R', 'P1', 'P2', 'E1', 'E2'), 65000) | {'X': 65100}
    return (
        copy.deepcopy(
            {
                'units': {'rate': 'Gb/s', 'time': 'ms', 'resolution': 1},
                'network': {
                    'nodes': {
                        name: {'asn': asn, **FACTS} for name, asn in routers.items()
                    },
                    'links': {
                        name: {
                            'ends': name.split('-'),
                            'capacity': capacity,
                            'delay': 1,
                        }
                        | ({} if metric is None else {'metric': metric})
                        for name, (metric, capacity) in LINKS.items()
                    },
                },
                'domains': {
                    'wan': {
                        'nodes': '**',
                        'spf_delay': 10,
                        'decision_delay': 10,
                        'controller_delay': 1000,
                        'forwarding': {
                            'routing': 'bgp',
                            'igp': 'shortest_paths',
                            'admission': 'none',
                        },
                        'meshes': {
                            'gold': {'demands': 'gold', 'count': 2, **MESH},
                            'bulk': {'demands': 'bulk', 'count': 1, **MESH},
                        },
                    }
                },
                'demands': {
                    'x1': {
                        'source': 'R',
                        'destination': 'X',
                        'rate': 10,
                        'priority': 1,
                    },
                    'gold': {
                        'source': 'R',
                        'destination': 'X',
                        'rate': 40,
                        'priority': 0,
                    },
                    'bulk': {
                        'source': 'R',
                        'destination': 'X',
                        'rate': 40,
                        'priority': 1,
                    },
                },
                'questions': {
                    'loss': {
                        'type': 'loss_over_time',
                        'demands': '**',
                        'horizon': 60000,
                        **question,
                    }
                },
            }
            | ({} if failure is None else {'failures': {'cut': failure}})
        )
        | {}
    )


def cut(name, **question):
    kind = 'links' if '-' in name else 'nodes'
    return document({kind: name, 'effect': 'down'}, failures='cut', **question)


# The best path first. A mesh takes as many as it has tunnels, of those whose
# links the controller knows.
PATHS = {
    ('gold', 'R', 'E1'): ('R P1 E1', 'R P2 E1', 'R P1 P2 E1'),
    ('bulk', 'R', 'E1'): ('R P2 E1', 'R P1 P2 E1'),
    ('gold', 'R', 'E2'): ('R P2 E2', 'R P1 P2 E2'),
    ('bulk', 'R', 'E2'): ('R P2 E2', 'R P1 P2 E2'),
    ('gold', 'E1', 'E2'): ('E1 P2 E2',),
    ('bulk', 'E1', 'E2'): ('E1 P2 E2',),
    ('gold', 'E1', 'R'): ('E1 P1 R', 'E1 P2 R', 'E1 P2 P1 R'),
}


class Controller:
    """Answer with the hand-written paths and keep what was asked."""

    def __init__(self, bound, paths=PATHS, count=None, lsps=None):
        self.model, self.paths, self.asked = bound, paths, []
        self.lsps = lsps or {}
        """The numbers of the LSPs on a path, if not one more LSP for each path."""
        self.count = {'gold': 2, 'bulk': 1} if count is None else count
        links, nodes = bound.links, bound.nodes
        self.name = dict(enumerate(nodes.addresses))
        self.link = {}
        ends = links.column('end_a').targets, links.column('end_b').targets
        for row, a, b in zip(range(len(links)), *ends, strict=True):
            self.link[self.name[int(a)], self.name[int(b)]] = row
            self.link[self.name[int(b)], self.name[int(a)]] = row

    def __call__(self, request):
        self.asked.append(request)
        known = {(edge.link, self.name[edge.from_]) for edge in request.topology}
        tunnels = []
        for offer in request.offers:
            key = offer.mesh, self.name[offer.head], self.name[offer.tail]
            left, number = self.count[offer.mesh], 0
            for path in self.paths.get(key, ()):
                nodes = path.split()
                steps = [
                    (self.link[pair], pair[0])
                    for pair in zip(nodes, nodes[1:], strict=False)
                ]
                if left and known.issuperset(steps):
                    left -= 1
                    links = tuple(link for link, _ in steps)
                    ends = offer.mesh, offer.head, offer.tail
                    lsps = self.lsps.get(path, (number,))
                    tunnels.append(n.Tunnel(*ends, links, lsps))
                    number += 1
        return tunnels

    def loads(self, request):
        ends = {(link, pair[0]): pair for pair, link in self.link.items()}
        return {
            ends[edge.link, self.name[edge.from_]]: edge.loads
            for edge in request.topology
            if edge.loads
        }

    def offers(self, request):
        return {
            (offer.mesh, self.name[offer.head], self.name[offer.tail]): offer.rate
            for offer in request.offers
            if offer.rate
        }


def ask(doc, paths=PATHS, count=None, lsps=None, *, outputs=None, **options):
    if outputs is None:
        outputs = frontend.Outputs(loads=True)
    bound = n.build_model(doc)
    request = n.ask(bound, 'loss')
    controller = Controller(bound, paths, count, lsps)
    result = frontend.run(request, controller=controller, outputs=outputs, **options)
    (study,) = n.attach(bound, request, result).studies
    controller.study = study
    return study.runs[-1], controller


def volumes(run):
    return {row['leaf']['demand']: row['volume'] for row in run.loss}


def events(run, kind):
    return [event for event in run.events if event['kind'] == kind]


def path(tunnel):
    return (
        tunnel['mesh'],
        tunnel['head'],
        tunnel['tail'],
        ' '.join(link['link'] for link in tunnel['links']),
    )


def test_controller_cannot_return_lsp_numbers_in_a_list():
    with pytest.raises(TypeError, match='immutable links and LSPs'):
        ask(cut('E1-X'), lsps={'R P1 E1': [0]})


def test_controller_link_type_is_reported(monkeypatch):
    import numpy as np

    answer = Controller.__call__

    def numpy_links(controller, request):
        return [
            replace(tunnel, links=tuple(np.int64(link) for link in tunnel.links))
            for tunnel in answer(controller, request)
        ]

    monkeypatch.setattr(Controller, '__call__', numpy_links)
    with pytest.raises(TypeError, match=r'link.*int64'):
        ask(cut('E1-X'))


@pytest.mark.parametrize(
    ('failure', 'x1', 'gold', 'bulk'),
    [
        # Further on. x1: 10 x (20 + 10 + 50). The controller misses the failure
        # by a moment: gold loses 20 for 30000 + 1000 + 50.
        ('P1-E1', 800, 621000, 0),
        # At the head, which takes the tunnel out in 20.
        ('R-P1', 800, 400, 0),
        # The one tunnel of bulk is gone, and bulk does not move to gold. All 40
        # of gold and the 10 of x1 want P1-E1 of 35, where gold goes first:
        # gold loses 20 x 20 + 5 x (31050 - 20), x1 all it has while gold is there.
        ('R-P2', 310300, 155550, 1242000),
        # The egress loses its peer. At 80 it sends on by its tunnels to E2, and
        # x1 loops between E1 and P2 until 91.
        ('E1-X', 910, 3200, 3200),
        # The IGP removes the routes to E1 at 30. BGP hears of it from that and
        # moves to E2, so nobody waits for the controller. An IGP that kept the
        # routes for longer would add as much to all three.
        ('E1', 800, 3200, 3200),
    ],
)
def test_what_each_class_loses(failure, x1, gold, bulk):
    run, _ = ask(cut(failure))
    assert volumes(run) == {'x1': x1, 'gold': gold, 'bulk': bulk}
    assert run.run['status'] == 'converged'
    assert run.run['controller'] == {
        'period': 30000,
        'delay': 1000,
        'phase': 30000,
        'mode': 'worst',
    }


@pytest.mark.parametrize(
    ('phase', 'gold'),
    [(19, 20 * 31069), (20, 20 * 1070), (15000, 20 * 16050)],
)
def test_the_phase_moves_the_reads(phase, gold):
    """A read sees what is known at its instant, and a failure is known at 20."""
    run, _ = ask(cut('P1-E1', controller_phase=phase))
    assert volumes(run)['gold'] == gold


def test_what_the_controller_is_told():
    run, controller = ask(cut('E1-X'))
    healthy, _, later = controller.asked  # the healthy run, then this one
    name = {row: f'{a}-{b}' for (a, b), row in controller.link.items()}
    seen = {}
    for edge in healthy.topology:
        ends = set(name[edge.link].split('-'))
        (far,) = ends - {controller.name[edge.from_]}
        seen[controller.name[edge.from_], far] = edge.metric, edge.capacity
    assert seen == {
        pair: value
        for link, value in LINKS.items()
        if value[0] is not None
        for pair in (tuple(link.split('-')), tuple(link.split('-')[::-1]))
    }
    assert healthy.cycle == 0 and healthy.time < 0
    assert controller.offers(healthy) == {
        ('gold', 'R', 'E1'): 40,
        ('bulk', 'R', 'E1'): 40,
    }
    # Every router of the AS with a peer outside or a demand is an end.
    ends = ('R', 'E1', 'E2')
    pairs = {(offer.mesh, offer.head, offer.tail) for offer in healthy.offers}
    assert len(healthy.offers) == len(pairs) == 2 * len(ends) * (len(ends) - 1)
    # An external link is not in the IGP. The traffic has moved to E2.
    assert (later.cycle, later.time) == (1, 30000)
    assert [replace(e, loads=()) for e in later.topology] == [
        replace(e, loads=()) for e in healthy.topology
    ]
    assert controller.offers(later) == {
        ('gold', 'R', 'E2'): 40,
        ('bulk', 'R', 'E2'): 40,
    }
    # What the tunnels carry is not told: the controller knows what it planned.
    assert controller.loads(later) == {}


@pytest.mark.parametrize(
    ('priority', 'loads', 'reads'),
    [
        (
            0,
            {('R', 'P1'): ((0, 10),), ('P1', 'E1'): ((0, 10),)},
            [0, 1, 2],
        ),
        # Traffic of the meshes' own priority cannot change their tunnels.
        (1, {}, [0]),
    ],
)
def test_the_controller_reads_older_traffic_beside_the_tunnels(priority, loads, reads):
    """x1 stops at 20000 and is back at 40000."""
    doc = document(horizon=100000)
    doc['demands']['x1'].update(
        priority=priority, scale={'values': [1, 0, 1, 1, 1], 'every': 20000}
    )
    doc['demands']['gold']['priority'] = 1
    for mesh in doc['domains']['wan']['meshes'].values():
        mesh['traffic_matrix'] = 'measured'
    _, controller = ask(doc)
    assert controller.loads(controller.asked[0]) == loads
    assert [request.cycle for request in controller.asked] == reads
    if priority == 0:
        assert controller.loads(controller.asked[1]) == {}


def test_the_controller_is_asked_only_when_something_has_changed():
    run, controller = ask(document())
    assert len(controller.asked) == 1
    assert run.events == () and run.convergence['stable_from'] == 0
    assert volumes(run) == {'x1': 0, 'gold': 0, 'bulk': 0}


def test_runs_with_the_same_offers_start_from_one_settled_network():
    links = DIAMOND | {'B C': 40}
    demands = {'one': ('A', 'D', 60), 'two': ('B', 'C', 10)}
    paths = {
        ('gold', 'A', 'D'): ('A B D', 'A C D', 'A B C D', 'A C B D'),
        ('gold', 'B', 'C'): ('B C', 'B A C', 'B D C'),
    }
    names = [ends.replace(' ', '-') for ends in links]

    def simulate(*failures):
        """The calls of the controller, and the answer of each run with a failure."""
        doc = network(links, demands, failures=list(failures))
        doc['failures'] = {name: {'links': name, 'effect': 'down'} for name in failures}
        bound = n.build_model(doc)
        request = n.ask(bound, 'loss')
        controller = Controller(bound, paths)
        outputs = frontend.Outputs(delivery=True, loads=True)
        result = frontend.run(
            request,
            controller=controller,
            repeatable_controller=True,
            outputs=outputs,
        )
        answers = []
        for study in n.attach(bound, request, result).studies:
            for run in study.runs:
                if 'control' not in run.context:
                    answers.append(
                        (run.run, run.loss, run.downtime, run.peak, run.convergence)
                        + (run.events, run.delivery, run.loads)
                    )
        return [call.cycle for call in controller.asked], answers

    calls, together = simulate(*names)
    alone = [simulate(name) for name in names]
    assert len(together) == len(names)
    assert together == [answer for _, answers in alone for answer in answers]
    # The healthy tunnels are asked for once. Then each run asks for its own.
    assert calls.count(0) == 1
    assert calls[1:] == [cycle for own, _ in alone for cycle in own[1:]]


def test_a_controller_that_remembers_its_choice_meets_every_failure_afresh():
    links = {'A B': 60, 'B D': 60, 'A C': 15, 'C D': 15, 'B C': 10}

    class Keep(Controller):
        """Take A-B-D at cycle 0. Once A-B has failed, stay on A-C-D."""

        def __call__(self, request):
            live = {self.model.links.addresses[edge.link] for edge in request.topology}
            if request.cycle == 0:
                self.paths = {('gold', 'A', 'D'): ('A B D', 'A C D')}
            if 'A-B' not in live:
                self.paths = {('gold', 'A', 'D'): ('A C D', 'A B D')}
            return super().__call__(request)

    def lost(*failures):
        doc = network(links, {'one': ('A', 'D', 60)}, failures=list(failures))
        doc['failures'] = {name: {'links': name, 'effect': 'down'} for name in failures}
        bound = n.build_model(doc)
        request = n.ask(bound, 'loss')
        controller = Keep(bound, count={'gold': 1})
        frontend.check_request(request, controller=controller)
        result = frontend.run(request, controller=controller)
        return {
            study.runs[-1].context['study']: volumes(study.runs[-1])['one']
            for study in n.attach(bound, request, result).studies
        }

    alone = lost('A-B') | lost('B-C')
    assert alone['A-B'] > alone['B-C'] == 0
    assert lost('A-B', 'B-C') == lost('B-C', 'A-B') == alone


def test_the_events_name_the_tunnels():
    run, _ = ask(cut('P1-E1'))
    down = events(run, 'tunnel_down')
    assert [(e['instant'], path(e['element']['tunnel'])) for e in down] == [
        (0, ('wan/gold', 'E1', 'R', 'P1-E1 R-P1')),
        (0, ('wan/gold', 'R', 'E1', 'R-P1 P1-E1')),
    ]
    assert {e['cause']['link'] for e in down} == {'P1-E1'}
    (cycle,) = events(run, 'tunnels_installed')
    assert cycle['element'] == {'domain': 'wan'}
    assert (cycle['instant'], cycle['cycle'], cycle['read']) == (31050, 1, 30000)
    # LSP 0 of each group moves to the path of LSP 1, and LSP 1 to a third one.
    assert sorted((*path(t), t['lsps']) for t in cycle['removed']) == [
        ('wan/gold', 'E1', 'R', 'P1-E1 R-P1', (0,)),
        ('wan/gold', 'E1', 'R', 'P2-E1 R-P2', (1,)),
        ('wan/gold', 'R', 'E1', 'R-P1 P1-E1', (0,)),
        ('wan/gold', 'R', 'E1', 'R-P2 P2-E1', (1,)),
    ]
    assert sorted((*path(t), t['lsps']) for t in cycle['added']) == [
        ('wan/gold', 'E1', 'R', 'P2-E1 P1-P2 R-P1', (1,)),
        ('wan/gold', 'E1', 'R', 'P2-E1 R-P2', (0,)),
        ('wan/gold', 'R', 'E1', 'R-P1 P1-P2 P2-E1', (1,)),
        ('wan/gold', 'R', 'E1', 'R-P2 P2-E1', (0,)),
    ]
    assert run.convergence == {'stable_from': 31050, 'last_fib_update': 31050}


def test_a_failed_router_takes_down_the_tunnels_that_pass_it():
    run, _ = ask(cut('P1'))
    causes = {
        path(e['element']['tunnel'])[1:]: e['cause']['link']
        for e in events(run, 'tunnel_down')
    }
    assert causes == {
        ('R', 'E1', 'R-P1 P1-E1'): 'R-P1',
        ('R', 'E2', 'R-P1 P1-P2 P2-E2'): 'R-P1',
        ('E1', 'R', 'P1-E1 R-P1'): 'P1-E1',
    }


def test_a_run_that_ends_before_the_next_read_has_not_converged():
    run, _ = ask(cut('P1-E1', horizon=20000))
    assert run.run['status'] == 'deadline_exceeded'
    assert volumes(run)['gold'] == 20 * 20000


def test_a_class_without_a_path_is_dropped_at_the_head():
    paths = {key: rows for key, rows in PATHS.items() if key[0] == 'gold'}
    run, _ = ask(
        document(horizon=1000),
        paths,
        outputs=frontend.Outputs(delivery=True, loads=True),
    )
    assert volumes(run) == {'x1': 0, 'gold': 0, 'bulk': 40000}
    (bulk,) = [row for row in run.delivery if row['leaf']['demand'] == 'bulk']
    assert bulk['loss'] == {'no_route': 40}


def restart():
    """X sends to R by way of E1, which is off from 0 to 5000."""
    doc = document(horizon=100000)
    del doc['demands']['bulk'], doc['demands']['x1']
    del doc['domains']['wan']['meshes']['bulk'], doc['network']['links']['E2-X']
    doc['demands']['gold'].update(source='X', destination='R')
    doc['failures'] = {'off': {'nodes': 'E1', 'effect': 'down'}}
    doc['questions']['loss']['outages'] = [
        {'failures': 'off', 'start': 0, 'end': 5000},
    ]
    return doc


def test_a_router_that_restarts_waits_for_the_next_cycle():
    run, controller = ask(restart())
    assert [request.cycle for request in controller.asked] == [0]
    (cycle,) = events(run, 'tunnels_installed')
    assert (cycle['cycle'], cycle['instant'], cycle['removed']) == (1, 31050, ())
    assert [path(tunnel)[1:] for tunnel in cycle['added']] == [
        ('E1', 'R', 'P1-E1 R-P1'),
        ('E1', 'R', 'P2-E1 R-P2'),
    ]
    assert volumes(run) == {'gold': 40 * 31050}


def test_the_event_budget_has_one_boundary_with_a_controller():
    # The last event is the read at 90000. Four cancelled timers are not counted.
    stops = {}
    for budget in (116, 117, 118):
        run, _ = ask(restart(), event_budget=budget)
        stops[budget] = run.run['status'], run.covered
        assert volumes(run) == {'gold': 40 * 31050}
    assert stops == {
        116: ('budget_exceeded', (0, 90000)),
        117: ('converged', (0, 100000)),
        118: ('converged', (0, 100000)),
    }


def long_ring():
    """Eight links from A0 to A8 one way, and one link the other way."""
    names = [f'A{i}' for i in range(9)]
    links = [f'{a}-{b}' for a, b in zip(names, names[1:], strict=False)] + ['A0-A8']
    doc = document({'links': 'A0-A8', 'effect': 'down'}, failures='cut')
    doc['network'] = {
        'nodes': {name: dict(FACTS) for name in names},
        'links': {
            link: {'ends': link.split('-'), 'capacity': 100, 'metric': 1, 'delay': 1}
            for link in links
        },
    }
    wan = doc['domains']['wan']
    del wan['decision_delay'], wan['meshes']['bulk']
    wan['forwarding'] = {'routing': 'shortest_paths', 'admission': 'none'}
    doc['demands'] = {
        'gold': {'source': 'A0', 'destination': 'A8', 'rate': 40},
        'x1': {'source': 'A0', 'destination': 'A8', 'rate': 10},
    }
    return doc, {('gold', 'A0', 'A8'): ('A0 A8', ' '.join(names))}


@pytest.mark.parametrize('routing', ['shortest_paths', 'open_r'])
@pytest.mark.parametrize('record', [False, True])
def test_continuation_metadata_in_a_reused_start(routing, record, monkeypatch):
    doc, paths = long_ring()
    path = ('gold', 'A0', 'A8')
    paths[path] = paths[path][::-1]
    domain = doc['domains']['wan']
    domain['forwarding']['routing'] = routing
    domain['meshes']['gold']['count'] = 1
    bound = n.build_model(doc)
    request = n.ask(bound, 'loss')
    controller = Controller(bound, paths, {'gold': 1})
    warm = []
    original = _tunnels.TunnelControl._segments

    def segments(control, node, tail, links, lsp=None):
        result = original(control, node, tail, links, lsp)
        if result.tunnel is not None and len(links) > 6 and control.sim.env.now < 0:
            warm.append(tuple(offset for offset, _ in result.tunnel[2]))
        return result

    monkeypatch.setattr(_tunnels.TunnelControl, '_segments', segments)
    result = frontend.run(
        request,
        controller=controller,
        repeatable_controller=True,
        outputs=frontend.Outputs(recovery=record, delivery=True, loads=True),
    )
    (study,) = n.attach(bound, request, result).studies
    control, failed = study.runs
    assert sum(read.cycle == 0 for read in controller.asked) == 1
    assert warm == [(6,) if record else ()]
    if record:
        assert failed.recovery['initial'] == control.recovery['initial']
        (recorded,) = [
            tunnel
            for table in failed.recovery['initial']
            if table['node'] == 'A0'
            for route in table['routes']
            for tunnel in route.get('tunnels', ())
        ]
        assert [row['after_links'] for row in recorded['continuations']] == [6]


def test_a_path_too_long_for_one_list_is_installed_in_two_steps():
    """Without BGP a mesh joins the ends of its demands. A path of eight links
    needs a second list on the way. The head follows when that one is there."""
    doc, paths = long_ring()
    run, _ = ask(doc, paths, {'gold': 1}, outputs=frontend.Outputs(recovery=True))
    assert volumes(run) == {'gold': 40 * 31100, 'x1': 10 * 80}
    (cycle,) = events(run, 'tunnels_installed')
    assert cycle['instant'] == 31100
    assert len(cycle['added'][0]['links']) == 8
    (installed,) = (
        route['tunnels']
        for change in run.recovery['changes']
        if change['node'] == 'A0' and change['instant'] == 31100
        for route in change['routes']
        if 'tunnels' in route
    )
    (tunnel,) = installed
    (continuation,) = tunnel['continuations']
    assert continuation['after_links'] == 6
    assert (
        {key: value for key, value in tunnel.items() if key != 'continuations'},
    ) == (cycle['added'])
    assert [
        (change['instant'], route['tunnel_continuations'])
        for change in run.recovery['changes']
        if change['node'] == 'A6'
        for route in change['routes']
        if 'tunnel_continuations' in route
    ] == [(31050, (continuation['id'],))]


def test_the_second_list_goes_when_nothing_needs_it():
    doc, paths = long_ring()
    del doc['questions']['loss']['failures']
    doc['questions']['loss'].update(
        horizon=130000, outages=[{'failures': 'cut', 'start': 0, 'end': 40000}]
    )
    run, _ = ask(doc, paths, {'gold': 1})
    assert [e['instant'] for e in events(run, 'tunnels_installed')] == [31100, 61050]
    assert volumes(run)['gold'] == 40 * 31100


@pytest.mark.parametrize('restart_head', [True, False], ids=['restart', 'old-plan'])
def test_unused_continuations_are_withdrawn(restart_head):
    upper = ['S', *(f'M{i}' for i in range(1, 8)), 'D']
    lower = ['S', *(f'K{i}' for i in range(1, 8)), 'D']
    links = {
        f'{near} {far}': 400
        for nodes in (upper, lower)
        for near, far in zip(nodes[:-1], nodes[1:], strict=True)
    }
    if not restart_head:
        links['K1 M1'] = 400
    doc = network(
        links,
        {'d': ('S', 'D', 4)},
        fib={None: 3, 'K6': 40} if restart_head else {None: 3, 'S': 40},
        controller_phase=1,
    )
    doc['domains']['wan']['meshes']['gold']['count'] = 1
    if restart_head:
        outages(doc, ('K3-K4', 52, None))
        doc['failures']['off'] = {'nodes': 'S', 'effect': 'down'}
        doc['questions']['loss']['outages'].extend(
            {'failures': 'off', 'start': start, 'end': end}
            for start, end in ((20, 30), (50, 60))
        )
    else:
        outages(doc, ('K1-M1', 10, 25))

    class ChangingController(Controller):
        def __call__(self, request):
            if not self.asked:
                paths = (upper,)
            elif restart_head:
                # The second restart cancels the plan waiting for the lower list.
                paths = (lower,) if request.time < 55 else ()
            else:
                # The lower path is superseded before the head installs it.
                paths = (lower,) if 15 < request.time < 30 else (upper,)
            self.paths = {('gold', 'S', 'D'): tuple(' '.join(nodes) for nodes in paths)}
            return super().__call__(request)

    model = n.build_model(doc)
    request = n.ask(model, 'loss')
    controller = ChangingController(model, count={'gold': 1})
    result = frontend.run(
        request,
        controller=controller,
        outputs=frontend.Outputs(recovery=True, delivery=True),
    )
    (study,) = n.attach(model, request, result).studies
    run = study.runs[-1]
    recovery = run.recovery
    assert recovery is not None
    assert run.run['status'] == 'converged'

    def installed_continuations(node):
        return [
            route.get('tunnel_continuations', ())
            for table in (*recovery['initial'], *recovery['changes'])
            if table['node'] == node
            for route in table['routes']
            if route['destination'] == node and 'mesh' not in route
        ]

    lower_continuations = installed_continuations('K6')
    assert lower_continuations[-1] == ()
    upper_continuations = installed_continuations('M6')
    assert upper_continuations[0]
    if restart_head:
        assert upper_continuations[-1] == ()
    else:
        assert any(lower_continuations)
        assert upper_continuations[-1] == upper_continuations[0]
        assert volumes(run) == {'d': 0}


def test_recovery_records_a_missing_continuation_after_its_router_restarts(monkeypatch):
    nodes = ['S', *(f'M{i}' for i in range(1, 8)), 'D']
    doc = network(
        {f'{near} {far}': 40 for near, far in zip(nodes[:-1], nodes[1:], strict=True)},
        {'long': ('S', 'D', 4), 'short': ('M5', 'D', 4)},
        fib=1,
        horizon=45,
        controller_phase=40,
    )
    wan = doc['domains']['wan']
    wan.update(spf_delay=4, controller_period=50)
    wan['forwarding']['routing'] = 'open_r'
    for node in doc['network']['nodes'].values():
        node.update(detection_time=1, local_repair=False)
    doc['failures'] = {'off': {'nodes': 'M6', 'effect': 'down'}}
    doc['questions']['loss']['outages'] = [{'failures': 'off', 'start': 20, 'end': 25}]

    original = _tunnels.TunnelControl.start
    loss_nodes = set()

    def start(control):
        original(control)
        (((joint, tail, _), binding),) = control.joints.items()
        assert control.model.nodes[joint] == 'M6'
        device = control.sim.network.device(control.model.device_names[joint])

        def restore():
            device.add_local_sid(
                srv6.END_B6_ENCAPS_RED,
                structure=binding.sid.structure,
                flavors=binding.sid.flavors,
                sid=binding.sid.address,
                policy=(binding.color, control.model.endpoint(tail)),
            )

        # Reproduce a joint that gets its adjacency back before its binding SID.
        control.sim.at(
            control.model.seconds(22),
            lambda: device.remove_local_sid(binding.sid.address),
        )
        control.sim.at(control.model.seconds(31), restore)

        def locate_loss(_record, _events):
            report = control.sim.state.placement
            if report is not None:
                loss_nodes.update(
                    control.model.nodes[control.model.node_rows[where]]
                    for flow in control.model.flows
                    for reason, where, lost in report.demands[flow.id].drops
                    if reason == srv6.SID_UNKNOWN and lost
                )

        control.sim.timeline.on_record.append(locate_loss)

    monkeypatch.setattr(_tunnels.TunnelControl, 'start', start)
    run, controller = ask(
        doc,
        {('gold', 'S', 'D'): (' '.join(nodes),), ('gold', 'M5', 'D'): ('M5 M6 M7 D',)},
        {'gold': 1},
        outputs=frontend.Outputs(delivery=True, loads=True, recovery=True),
    )
    (head,) = [
        tunnel
        for table in run.recovery['initial']
        if table['node'] == 'S'
        for route in table['routes']
        for tunnel in route.get('tunnels', ())
    ]
    (continuation,) = head['continuations']
    assert continuation['after_links'] == 6
    own = [
        (table.get('instant', 0), route)
        for table in (*run.recovery['initial'], *run.recovery['changes'])
        if table['node'] == 'M6'
        for route in table['routes']
        if route['destination'] == 'M6' and 'mesh' not in route
    ]
    assert own[0][1]['tunnel_continuations'] == (continuation['id'],)
    after_restart = dict(own)[25]
    assert 'tunnel_continuations' not in after_restart
    assert {'link': 'M6-M7'} in after_restart['tunnel_egress']
    assert dict(own)[32]['tunnel_continuations'] == (continuation['id'],)
    for demand, delivered, drops in [
        ('long', 0, {'no_route': 4}),
        ('short', 4, {}),
    ]:
        (row,) = [
            row
            for row in run.delivery
            if row['leaf']['demand'] == demand
            and row['interval'][0] <= 25 < row['interval'][1]
        ]
        assert row['delivered'] == delivered
        assert row['loss'] == drops
    assert loss_nodes == {'M6'}
    # The packets are lost where they come in, at the router that lacks the part.
    (series,) = run.loads
    (lost,) = [
        loss
        for loss in series.loss
        if loss.cause == 'no_route' and loss.in_ is not None
    ]
    (roster,) = controller.study.scopes
    direction = roster.directions[lost.in_]
    assert (direction.link, direction.from_, direction.to) == ('M5-M6', 'M5', 'M6')
    assert [(i.start, i.end, i.value) for i in lost.intervals] == [(25, 32, 4)]


def test_what_is_given_at_one_instant_is_validated_once(monkeypatch):
    """The cost of a check grows with the network, and so did their number."""
    validated, original = [], srv6.require_valid

    def require_valid(state):
        validated.append(state.version)
        original(state)

    monkeypatch.setattr(srv6, 'require_valid', require_valid)
    run, _ = ask(*long_ring(), {'gold': 1})
    (cycle,) = events(run, 'tunnels_installed')
    assert len(cycle['added'][0]['links']) == 8
    # The ends and SIDs of all routers, the first tunnels of each of the two runs, the
    # joint, and its head.
    assert len(validated) == 5


# -- cycles that overlap -----------------------------------------------------------


def network(links, demands, *, fib=3, names=None, metrics=None, **question):
    """Meshes without BGP. A port notices a failure in 5, an SPF run takes 2, and
    the answer to a read comes 2 later.

    `links` maps the two ends to a capacity. `names` gives a link another name.
    """
    names, metrics = names or {}, metrics or {}
    fib = fib if isinstance(fib, dict) else {None: fib}
    nodes = dict.fromkeys(node for ends in links for node in ends.split())
    return {
        'units': {'rate': 'Gb/s', 'time': 'ms', 'resolution': 1},
        'network': {
            'nodes': {
                node: {
                    **FACTS,
                    'detection_time': 5,
                    'fib_update_time': fib.get(node, fib[None]),
                }
                for node in nodes
            },
            'links': {
                names.get(ends, ends.replace(' ', '-')): {
                    'ends': ends.split(),
                    'capacity': capacity,
                    'metric': metrics.get(ends, 1),
                    'delay': 1,
                }
                for ends, capacity in links.items()
            },
        },
        'domains': {
            'wan': {
                'nodes': '**',
                'spf_delay': 2,
                'controller_period': 20,
                'controller_delay': 2,
                'forwarding': {'routing': 'shortest_paths', 'admission': 'none'},
                'meshes': {'gold': {'demands': '**', 'count': 2, **MESH}},
            }
        },
        'demands': {
            name: {'source': source, 'destination': destination, 'rate': rate}
            for name, (source, destination, rate) in demands.items()
        },
        'questions': {
            'loss': {
                'type': 'loss_over_time',
                'demands': '**',
                'horizon': 400,
                **question,
            }
        },
    }


def outages(doc, *rows):
    """Cut links, each given with its start and its end, or None for no end."""
    doc['failures'] = {
        link: {'links': link, 'effect': 'down'} for link in {row[0] for row in rows}
    }
    doc['questions']['loss']['outages'] = [
        {'failures': link, 'start': start} | ({} if end is None else {'end': end})
        for link, start, end in rows
    ]
    return doc


def test_recovery_keeps_a_restarted_heads_retained_tunnel_until_withdrawal():
    doc = network(
        {'S D': 40, 'S A': 40, 'S B': 40, 'A B': 40},
        {'d': ('S', 'D', 3)},
        fib={None: 25, 'S': 20},
        horizon=80,
        controller_phase=1,
    )
    doc['domains']['wan'].update(spf_delay=4, controller_delay=4)
    doc['domains']['wan']['forwarding']['routing'] = 'open_r'
    for name, node in doc['network']['nodes'].items():
        node.update(detection_time=1 if name in ('S', 'B') else 2, local_repair=False)
    outages(doc, ('S-A', 0, None))
    doc['failures']['off'] = {'nodes': 'S', 'effect': 'down'}
    doc['questions']['loss']['outages'].append(
        {'failures': 'off', 'start': 20, 'end': 29}
    )
    run, _ = ask(
        doc,
        {('gold', 'S', 'D'): ('S D',)},
        {'gold': 2},
        outputs=frontend.Outputs(delivery=True, recovery=True),
    )
    assert [(row['interval'], row['delivered']) for row in run.delivery] == [
        ((0, 20), 3),
        ((20, 29), 0),
        ((29, 33), 3),
        ((33, 80), 0),
    ]

    def route_at(at):
        return [
            route
            for table in (*run.recovery['initial'], *run.recovery['changes'])
            if table['node'] == 'S' and table.get('instant', 0) <= at
            for route in table['routes']
            if route['destination'] == 'D' and 'mesh' in route
        ][-1]

    assert route_at(29) == route_at(0)
    assert route_at(33).get('tunnels', ()) == ()


@pytest.mark.parametrize('write_delay', [0, 3])
def test_recovery_tracks_policy_withdrawal_while_the_head_is_off(
    write_delay, monkeypatch
):
    nodes = [f'A{i}' for i in range(15)]
    doc = network(
        {f'{a} {b}': 100 for a, b in zip(nodes[:-1], nodes[1:], strict=True)},
        {'d': ('A0', 'A14', 20)},
        fib={None: 1, 'A0': 30},
        horizon=145,
        controller_phase=5,
    )
    domain = doc['domains']['wan']
    domain.update(controller_period=65, controller_delay=3)
    domain['forwarding']['routing'] = 'open_r'
    domain['meshes']['gold']['count'] = 1
    for node in doc['network']['nodes'].values():
        node['detection_time'] = 1
    doc['failures'] = {'off': {'nodes': 'A0', 'effect': 'down'}}
    doc['questions']['loss']['outages'] = [{'failures': 'off', 'start': 2, 'end': 15}]
    if write_delay:
        sync = _tunnels.TunnelControl._sync

        def delayed(control, router):
            at = control.model.offset(control.sim.env.now)
            if at == 8 and control.model.nodes[router] == 'A0':
                # The disabled head acknowledges the cycle while its FIB still
                # holds the old lists. It programs the withdrawal later.
                control.sim.at(
                    control.model.seconds(at + write_delay),
                    lambda: sync(control, router),
                )
                return 0
            return sync(control, router)

        monkeypatch.setattr(_tunnels.TunnelControl, '_sync', delayed)
    run, _ = ask(
        doc,
        {('gold', 'A0', 'A14'): (' '.join(nodes),)},
        {'gold': 1},
        outputs=frontend.Outputs(recovery=True, delivery=True, loads=True),
    )
    assert [row['instant'] for row in events(run, 'tunnels_installed')] == [8]
    (withdrawal,) = [
        change
        for change in run.recovery['changes']
        if change['node'] == 'A0'
        and any(
            route.get('mesh') and route['destination'] == 'A14'
            for route in change['routes']
        )
    ]
    assert withdrawal['instant'] == 8 + write_delay
    assert withdrawal['controller'] == {
        'cycle': 1,
        'read': 5,
        'ready': 8,
        'events': {'first': 2, 'last': 2},
    }
    for instant, available in [
        (7 + write_delay, True),
        (8 + write_delay, False),
        (14, False),
        (15, False),
    ]:
        route = [
            route
            for table in (*run.recovery['initial'], *run.recovery['changes'])
            if table['node'] == 'A0' and table.get('instant', 0) <= instant
            for route in table['routes']
            if route['destination'] == 'A14' and 'mesh' in route
        ][-1]
        assert bool(route.get('tunnels')) == available, instant


@pytest.mark.parametrize('length', [7, 8, 14])
@pytest.mark.parametrize('record', [False, True])
def test_withdraw_the_head_before_its_binding_sids(length, record, monkeypatch):
    removed = []
    original = _tunnels.TunnelControl._drop_joints

    def drop_joints(control):
        before = set(control.joints)
        original(control)
        removed.extend(
            control.model.offset(control.sim.env.now)
            for _ in before - control.joints.keys()
        )

    monkeypatch.setattr(_tunnels.TunnelControl, '_drop_joints', drop_joints)
    nodes = ['S', *(f'M{i}' for i in range(1, length)), 'D']
    links = {'S A': 40, 'S B': 40, 'A B': 40}
    links.update(
        {f'{near} {far}': 40 for near, far in zip(nodes[:-1], nodes[1:], strict=True)}
    )
    doc = network(
        links,
        {'d': ('S', 'D', 4)},
        fib={None: 1, 'S': 20},
        horizon=55,
        controller_phase=23,
    )
    wan = doc['domains']['wan']
    wan.update(spf_delay=4, controller_period=40, controller_delay=3)
    wan['forwarding']['routing'] = 'open_r'
    for name, node in doc['network']['nodes'].items():
        node.update(detection_time=2 if name in ('A', 'D') else 1, local_repair=False)
    outages(doc, ('S-A', 0, None))
    doc['failures']['off'] = {'nodes': 'S', 'effect': 'down'}
    doc['questions']['loss']['outages'].append(
        {'failures': 'off', 'start': 20, 'end': 25}
    )
    run, _ = ask(
        doc,
        {('gold', 'S', 'D'): (' '.join(nodes),)},
        {'gold': 2},
        outputs=frontend.Outputs(delivery=True, recovery=record),
    )
    assert [
        (row['interval'], row['delivered'], row['loss']) for row in run.delivery
    ] == [
        ((0, 20), 4, {}),
        ((20, 25), 0, {}),
        ((25, 33), 4, {}),
        ((33, 55), 0, {'no_route': 4}),
    ]
    assert removed == [33] * ((length - 1) // 6)


DIAMOND = {'A B': 40, 'A C': 40, 'B D': 40, 'C D': 40}
TWO_DIAMONDS = DIAMOND | {'D E': 40, 'E F': 40, 'E G': 40, 'F H': 40, 'G H': 40}
TWO_PATHS = {
    ('gold', 'A', 'D'): ('A B D', 'A C D'),
    ('gold', 'E', 'H'): ('E F H', 'E G H'),
}


def test_each_head_records_its_own_installation_in_one_cycle():
    doc = network(
        TWO_DIAMONDS,
        {'one': ('A', 'D', 20), 'two': ('E', 'H', 20)},
        fib={None: 3, 'E': 10},
    )
    outages(doc, ('B-D', 0, None), ('F-H', 0, None))
    run, _ = ask(doc, TWO_PATHS, {'gold': 1}, outputs=frontend.Outputs(recovery=True))

    assert volumes(run) == {'one': 20 * 25, 'two': 20 * 32}
    assert installed(run) == [(1, 32, ['A-C C-D', 'E-G G-H'])]
    assert recorded_installs(run) == [
        (
            'A',
            25,
            {'cycle': 1, 'read': 20, 'ready': 22, 'events': {'first': 0, 'last': 0}},
        ),
        (
            'E',
            32,
            {'cycle': 1, 'read': 20, 'ready': 22, 'events': {'first': 0, 'last': 0}},
        ),
    ]


def test_installation_in_a_pending_table_can_coincide_with_a_later_answer():
    doc = network(
        TWO_DIAMONDS,
        {'one': ('A', 'D', 20), 'two': ('E', 'H', 20)},
        fib={None: 0, 'E': 35},
    )
    outages(doc, ('B-D', 27, None), ('F-H', 0, None))
    run, _ = ask(doc, TWO_PATHS, {'gold': 1}, outputs=frontend.Outputs(recovery=True))

    # E began writing its IGP table at 7. It takes the tunnels ready at 22
    # and finishes at 42, as A installs the second answer without delay.
    assert volumes(run) == {'one': 20 * (42 - 27), 'two': 20 * 42}
    assert installed(run) == [(1, 42, ['E-G G-H']), (2, 42, ['A-C C-D'])]
    assert recorded_installs(run) == [
        (
            'A',
            42,
            {'cycle': 2, 'read': 40, 'ready': 42, 'events': {'first': 27, 'last': 27}},
        ),
        (
            'E',
            42,
            {'cycle': 1, 'read': 20, 'ready': 22, 'events': {'first': 0, 'last': 0}},
        ),
    ]


def test_last_tunnel_path_change_matches_the_end_of_loss():
    rng = Random(6212)
    for seed in range(100):
        rates = rng.randint(1, 20), rng.randint(1, 20)
        cuts = rng.randrange(45), rng.randrange(45)
        links = {ends: rng.randint(30, 80) for ends in TWO_DIAMONDS}
        doc = network(
            links,
            {'one': ('A', 'D', rates[0]), 'two': ('E', 'H', rates[1])},
            fib={
                None: rng.randrange(40),
                'A': rng.randrange(40),
                'E': rng.randrange(40),
            },
            metrics={ends: rng.randint(1, 10) for ends in links},
            controller_phase=rng.randint(1, 20),
        )
        doc['domains']['wan']['controller_delay'] = rng.randrange(30)
        outages(doc, ('B-D', cuts[0], None), ('F-H', cuts[1], None))
        run, _ = ask(
            doc,
            TWO_PATHS,
            {'gold': 1},
            outputs=frontend.Outputs(recovery=True, delivery=True),
        )

        updates = {}
        for change in run.recovery['changes']:
            for route in change['routes']:
                if route.get('mesh') == 'wan/gold' and route['tunnels']:
                    updates[change['node']] = change['instant']
        for name, head, cut, rate in zip(
            ('one', 'two'), ('A', 'E'), cuts, rates, strict=True
        ):
            last_loss = max(
                row['interval'][1]
                for row in run.delivery
                if row['leaf']['demand'] == name and row['offered'] > row['delivered']
            )
            assert (
                updates[head] == last_loss == cut + Fraction(volumes(run)[name], rate)
            ), (
                seed,
                name,
            )


def recorded_installs(run):
    return [
        (change['node'], change['instant'], change['controller'])
        for change in run.recovery['changes']
        if 'controller' in change
    ]


@pytest.mark.parametrize(
    ('routing', 'failed', 'other', 'first', 'last', 'other_install'),
    [
        ('open_r', 'B-D', None, 1200, 1200, None),
        ('open_r', 'B-D', 1900, 1200, 1900, 2200),
        ('shortest_paths', 'A', 1900, 1700, 1900, 2200),
        ('shortest_paths', 'A', 2150, 1700, 1700, 3200),
    ],
    ids=['O1', 'O2', 'N1', 'N2'],
)
def test_a_cycle_records_the_event_it_sees_after_the_outage_ends(
    routing, failed, other, first, last, other_install
):
    doc = network(
        TWO_DIAMONDS,
        {'one': ('A', 'D', 10), 'two': ('E', 'H', 10)},
        fib=100,
        metrics={'A C': 3, 'C D': 3, 'E G': 3, 'G H': 3},
        controller_phase=1000,
        horizon=6000,
    )
    wan = doc['domains']['wan']
    wan.update(
        spf_delay=1 if routing == 'open_r' else 0,
        controller_period=1000,
        controller_delay=100,
    )
    wan['forwarding']['routing'] = routing
    for node in doc['network']['nodes'].values():
        node.update(detection_time=50, local_repair=False)
    if routing == 'shortest_paths':
        for link in doc['network']['links'].values():
            link['delay'] = 0
    cuts = [('B-D', 1200, 1700)]
    if other is not None:
        cuts.append(('E-F', other, None))
    outages(doc, *cuts)
    if failed == 'A':
        doc['failures']['B-D'] = {'nodes': 'A', 'effect': 'down'}
    run, _ = ask(doc, TWO_PATHS, {'gold': 1}, outputs=frontend.Outputs(recovery=True))

    def answer(cycle, first, last):
        return {
            'cycle': cycle,
            'read': cycle * 1000,
            'ready': cycle * 1000 + 100,
            'events': {'first': first, 'last': last},
        }

    expected = [('A', 2200, answer(2, first, last))]
    if other_install == 2200:
        expected.append(('E', 2200, answer(2, first, last)))
    if other_install == 3200:
        expected.append(('E', 3200, answer(3, other, other)))
    assert recorded_installs(run) == expected


def test_a_cycle_consumes_a_head_return_while_the_destination_is_down():
    doc = network(
        TWO_DIAMONDS,
        {'one': ('A', 'D', 10), 'two': ('E', 'H', 10)},
        fib=100,
        metrics={'A C': 3, 'C D': 3, 'E G': 3, 'G H': 3},
        controller_phase=1000,
        horizon=8000,
    )
    doc['domains']['wan'].update(
        spf_delay=0, controller_period=1000, controller_delay=100
    )
    for node in doc['network']['nodes'].values():
        node.update(detection_time=50, local_repair=False)
    for link in doc['network']['links'].values():
        link['delay'] = 0
    outages(doc, ('B-D', 1200, 1700), ('C-D', 1300, 5500), ('E-F', 3200, None))
    doc['failures'].update(
        {
            'B-D': {'nodes': 'A', 'effect': 'down'},
            'C-D': {'nodes': 'D', 'effect': 'down'},
        }
    )
    run, _ = ask(doc, TWO_PATHS, {'gold': 1}, outputs=frontend.Outputs(recovery=True))

    assert recorded_installs(run) == [
        (
            'E',
            4200,
            {
                'cycle': 4,
                'read': 4000,
                'ready': 4100,
                'events': {'first': 3200, 'last': 3200},
            },
        ),
        (
            'A',
            6200,
            {
                'cycle': 6,
                'read': 6000,
                'ready': 6100,
                'events': {'first': 5500, 'last': 5500},
            },
        ),
    ]


def test_the_newest_answer_owns_every_policy_in_the_same_fib_write():
    links = {
        'A Am': 40,
        'Am A2': 40,
        'A An': 40,
        'An A2': 40,
        'A2 B': 40,
        'B Bm': 40,
        'Bm B2': 40,
        'B Bn': 40,
        'Bn B2': 40,
    }
    doc = network(
        links,
        {'a': ('A', 'A2', 10), 'b': ('A', 'B2', 10)},
        fib={None: 0, 'A': 45, 'Am': 45, 'An': 45, 'A2': 45},
        controller_phase=20,
        horizon=200,
    )
    domain = doc['domains']['wan']
    domain['spf_delay'] = 0
    domain['meshes']['gold']['count'] = 1
    for node in doc['network']['nodes'].values():
        node.update(detection_time=1, local_repair=False)
    for link in doc['network']['links'].values():
        link['delay'] = 0
    outages(doc, ('Am-A2', 0, None), ('Bm-B2', 21, None))
    paths = {
        ('gold', 'A', 'A2'): ('A Am A2', 'A An A2'),
        ('gold', 'A', 'B2'): ('A Am A2 B Bm B2', 'A An A2 B Bm B2', 'A An A2 B Bn B2'),
    }
    run, _ = ask(doc, paths, {'gold': 1}, outputs=frontend.Outputs(recovery=True))
    assert recorded_installs(run) == [
        (
            'A',
            46,
            {'cycle': 2, 'read': 40, 'ready': 42, 'events': {'first': 0, 'last': 21}},
        )
    ]
    (change,) = [row for row in run.recovery['changes'] if 'controller' in row]
    assert {route['destination'] for route in change['routes']} == {'A2', 'B2'}


def test_a_different_replacement_path_keeps_the_cause_of_the_unwritten_path():
    doc = network(
        DIAMOND | {'A K': 40, 'K D': 40},
        {'one': ('A', 'D', 10)},
        fib=45,
        metrics={'A C': 3, 'C D': 3, 'A K': 6, 'K D': 6},
        controller_phase=20,
    )
    doc['domains']['wan']['spf_delay'] = 0
    for node in doc['network']['nodes'].values():
        node.update(detection_time=1, local_repair=False)
    for link in doc['network']['links'].values():
        link['delay'] = 0
    outages(doc, ('B-D', 0, None), ('C-D', 21, None))
    paths = {('gold', 'A', 'D'): ('A B D', 'A C D', 'A K D')}
    run, _ = ask(doc, paths, {'gold': 1}, outputs=frontend.Outputs(recovery=True))

    assert installed(run) == [(2, 46, ['A-K K-D'])]
    assert recorded_installs(run) == [
        (
            'A',
            46,
            {'cycle': 2, 'read': 40, 'ready': 42, 'events': {'first': 0, 'last': 21}},
        ),
    ]


def installed(run):
    return [
        (e['cycle'], e['instant'], [path(t)[3] for t in e['added']])
        for e in events(run, 'tunnels_installed')
    ]


def test_a_slow_head_does_not_delay_another_one():
    """A has its new table at 7 + 50. E needs 3, and gets its path at 42."""
    links = DIAMOND | {'D E': 40, 'E F': 40, 'E G': 40, 'F H': 40, 'G H': 40}
    doc = network(
        links, {'one': ('A', 'D', 20), 'two': ('E', 'H', 20)}, fib={None: 3, 'A': 50}
    )
    outages(doc, ('B-D', 0, None), ('F-H', 27, None))
    paths = {
        ('gold', 'A', 'D'): ('A B D', 'A C D'),
        ('gold', 'E', 'H'): ('E F H', 'E G H'),
    }
    run, _ = ask(doc, paths, {'gold': 1})
    assert volumes(run) == {'one': 20 * 57, 'two': 20 * (45 - 27)}
    assert installed(run) == [(2, 45, ['E-G G-H']), (1, 57, ['A-C C-D'])]
    assert run.convergence['stable_from'] == 57


def test_a_newer_program_takes_the_place_of_one_not_yet_installed():
    """The answer of 22 goes over C-D, which fails at 27 when B-D is back. The one
    of 42 comes before the table of 57 and keeps the old path."""
    doc = network(DIAMOND, {'one': ('A', 'D', 20)}, fib=50)
    outages(doc, ('B-D', 0, 27), ('C-D', 27, None))
    paths = {('gold', 'A', 'D'): ('A B D', 'A C D')}
    run, controller = ask(doc, paths, {'gold': 1})
    assert volumes(run) == {'one': 20 * 27}
    assert installed(run) == []
    assert [request.cycle for request in controller.asked] == [0, 1, 2]
    assert run.run['status'] == 'converged'


STITCHED = {f'{a} {b}': 100 for a, b in zip('ABCDEFG', 'BCDEFG', strict=False)} | {
    'A I': 100,
    'G H': 100,
    'H I': 100,
    'G K': 100,
    'K I': 100,
}
METRICS = {'A I': 100, 'H I': 50}
LONG = {('gold', 'A', 'I'): ('A I', 'A B C D E F G H I', 'A B C D E F G K I')}


def stitched():
    demand = {'one': ('A', 'I', 40)}
    doc = network(STITCHED, demand, fib=50, metrics=METRICS, controller_phase=30)
    doc['domains']['wan']['controller_period'] = 40
    return doc


def lossy_links(controller):
    """The links that lose traffic, and the routers that do."""
    places = {(place, where) for place, where, *_ in located(controller.study)}
    return {where if place == 'at' else where.link for place, where in places}


@pytest.mark.parametrize(
    ('rows', 'loss', 'cycles'),
    [
        # The answer of 32 goes by a second list at G, there at 82, and by H. The
        # head has it at 132.
        ([('A-I', 0, None)], 132, [(1, 132, 'H')]),
        # H-I fails and the answer of 72 comes before the list at G is there.
        # G gets the list by K in the same table. The head never hears of H.
        ([('A-I', 0, None), ('H-I', 41, None)], 132, [(2, 132, 'K')]),
        # The answer of 112 finds the list by H in use: the head was given it at
        # 82. The one by K is there at 162 and the head follows at 212.
        (
            [('A-I', 0, None), ('H-I', 81, None)],
            212,
            [(1, 132, 'H'), (3, 212, 'K')],
        ),
        # The first link is back before the list at G is there: nothing changes.
        ([('A-I', 0, 41)], 41, []),
        # It is back when the head has been given the long path. The answer of 112
        # takes that away again before it is in the table.
        ([('A-I', 0, 81)], 81, []),
    ],
)
def test_a_newer_program_between_a_joint_and_its_head(rows, loss, cycles):
    """A path of eight links goes on by a second list at G, the seventh router.

    Reads at 30, 70 and 110, and tables take 50. The IGP uses neither link that
    fails, so it has no new tables. Traffic that reaches G must find the rest of
    the path that its head has: it is lost only on failed links.
    """
    doc = stitched()
    run, controller = ask(outages(doc, *rows), LONG, {'gold': 1})
    assert volumes(run) == {'one': 40 * loss}
    assert [
        (cycle, instant, 'H' if 'G-H' in added[0] else 'K')
        for cycle, instant, added in installed(run)
    ] == cycles
    assert lossy_links(controller) <= {link for link, *_ in rows}


def test_a_head_waits_for_a_joint_that_waits_for_the_igp():
    """The IGP learns of the failure at 5 and the SPF run of G ends at 105. Only then
    does G have a route to the SID of its list, given at 32: 105 + 50 + 50."""
    doc = stitched()
    doc['domains']['wan']['spf_delay'] = 100
    run, controller = ask(outages(doc, ('A-I', 0, None)), LONG, {'gold': 1})
    assert volumes(run) == {'one': 40 * 205}
    assert lossy_links(controller) == {'A-I'}


# -- ties --------------------------------------------------------------------------


@pytest.mark.parametrize('nodes', ['ABCD', 'KLMZ'])
@pytest.mark.parametrize('swap', [False, True])
@pytest.mark.parametrize(
    ('rate', 'by_b', 'by_c', 'lost'),
    [
        # The one unit takes LSP 0. If that goes by B, it is lost beyond it.
        (1, (0,), (1,), 1),
        (1, (1,), (0,), 0),
        # Of three units, LSP 0 takes the first and the third.
        (3, (0,), (1,), 2),
        (3, (1,), (0,), 1),
        # Of four units on three LSPs, LSP 0 takes the first and the fourth.
        (4, (0,), (1, 2), 2),
        (4, (1,), (0, 2), 1),
    ],
)
def test_units_take_the_lsps_by_number(nodes, swap, rate, by_b, by_c, lost):
    """Neither links nor routers decide by their names."""
    a, b, c, d = nodes
    links = dict.fromkeys((f'{a} {b}', f'{a} {c}', f'{b} {d}', f'{c} {d}'), 40)
    names = {f'{a} {b}': 'zz' if swap else 'aa', f'{a} {c}': 'mm', f'{b} {d}': 'cut'}
    doc = network(links, {'one': (a, d, rate)}, names=names, controller_phase=20)
    doc['domains']['wan']['meshes']['gold']['count'] = len(by_b + by_c)
    outages(doc, ('cut', 0, None))
    paths = {('gold', a, d): (f'{a} {b} {d}', f'{a} {c} {d}')}
    run, _ = ask(doc, paths, lsps={f'{a} {b} {d}': by_b, f'{a} {c} {d}': by_c})
    assert volumes(run) == {'one': lost * 25}


@pytest.mark.parametrize(
    ('rates', 'lost'),
    [
        # Each demand goes on where the one before it stopped. Units 0 and 2 of all
        # take LSP 0, which fails beyond the head.
        ((1, 1, 1), (1, 0, 1)),
        ((1, 3), (1, 1)),
        ((2, 2), (1, 1)),
    ],
)
def test_demands_share_the_lsps_in_one_sequence(rates, lost):
    links = dict.fromkeys(('A B', 'A C', 'B D', 'C D'), 40)
    demands = {f'd{i}': ('A', 'D', rate) for i, rate in enumerate(rates)}
    doc = network(links, demands, names={'B D': 'cut'}, controller_phase=20)
    doc['questions']['loss']['horizon'] = 20
    outages(doc, ('cut', 0, None))
    run, _ = ask(doc, {('gold', 'A', 'D'): ('A B D', 'A C D')})
    assert volumes(run) == {f'd{i}': units * 20 for i, units in enumerate(lost)}


def test_the_lsps_that_are_left_share_the_units_again():
    """LSP 0 fails at the head, which takes it out in 5. Unit 0 moves to LSP 1. Unit
    1 had LSP 1 and moves to the second one left, LSP 2, which is broken further on."""
    links = dict.fromkeys(('A B', 'A C', 'A E', 'B D', 'C D', 'E D'), 40)
    names = {'A B': 'near', 'E D': 'far'}
    demands = {'d0': ('A', 'D', 1), 'd1': ('A', 'D', 1)}
    doc = network(links, demands, names=names, controller_phase=20)
    doc['questions']['loss']['horizon'] = 20
    doc['domains']['wan']['meshes']['gold']['count'] = 3
    outages(doc, ('near', 0, None), ('far', 0, None))
    paths = {('gold', 'A', 'D'): ('A B D', 'A C D', 'A E D')}
    run, _ = ask(doc, paths, {'gold': 3})
    assert volumes(run) == {'d0': 5, 'd1': 15}


@pytest.mark.parametrize('swap', [False, True])
@pytest.mark.parametrize(('by_b', 'lost'), [(0, 1 + 2), (1, 1 + 1)])
def test_a_full_link_takes_the_lsps_by_number(swap, by_b, lost):
    """Two tunnels bring 2 each to R-S, which has room for 3. The LSP with the lower
    number passes 2. What goes on by B is lost on the link that fails."""
    links = {'A R': 40, 'R S': 3, 'S B': 40, 'S C': 40, 'B D': 40, 'C D': 40}
    names = {'S B': 'zz' if swap else 'aa', 'S C': 'mm', 'B D': 'cut'}
    doc = network(links, {'one': ('A', 'D', 4)}, names=names, controller_phase=20)
    doc['questions']['loss']['horizon'] = 20
    outages(doc, ('cut', 0, None))
    lsps = {'A R S B D': (by_b,), 'A R S C D': (1 - by_b,)}
    run, _ = ask(doc, {('gold', 'A', 'D'): tuple(lsps)}, lsps=lsps)
    assert volumes(run) == {'one': lost * 20}


def two_exits(ends, demands, *, slow=None):
    """An AS of R, E and any P, and an AS each for the others. D is reached over
    equal AS paths, and a router's name decides between them. A link is named by
    its ends unless *ends* says otherwise, and 'cut' fails at 0. No router has a
    new table before 80, and *slow* has none before the end."""
    names = sorted({node for pair in ends.values() for node in pair})
    inside = {name for name in names if name in 'RE' or name[0] == 'P'}
    systems = {
        name: 65000 if name in inside else 65001 + ord(name[0]) for name in names
    }
    doc = document()
    doc['network'] = {
        'nodes': {
            name: {'asn': systems[name], **FACTS}
            | ({'fib_update_time': 20000} if name == slow else {})
            for name in names
        },
        'links': {
            name: {'ends': list(pair), 'capacity': 40, 'delay': 1}
            | ({'metric': 1} if inside.issuperset(pair) else {})
            for name, pair in ends.items()
        },
    }
    doc['demands'] = {
        name: {'source': a, 'destination': b, 'rate': rate}
        for name, (a, b, rate) in demands.items()
    }
    return outages(doc, ('cut', 0, None))


@pytest.mark.parametrize('routers', [1, 2])
def test_planes_with_one_as_number_have_lsps_of_their_own(routers):
    """No link joins the planes P and Q, so no LSP can run from one to the other."""
    ends = {}
    for plane in 'PQ':
        first, last = f'{plane}1', f'{plane}{routers}'
        ends |= {f'S-{first}': ('S', first), f'{last}-T': (last, 'T')}
        if routers == 2:
            ends[f'{first}-{last}'] = first, last
    ends['cut'] = ends.pop('S-P1')
    doc = two_exits(ends, {'one': ('S', 'T', 8)})
    doc['domains']['wan']['meshes'] = {'gold': {'demands': 'one', 'count': 1, **MESH}}
    inside = [f'{plane}1 {plane}2' for plane in 'PQ' if routers == 2]
    inside += [' '.join(path.split()[::-1]) for path in inside]
    paths = {('gold', *path.split()): (path,) for path in inside}
    seen = {}
    for q in 65000, 65001:
        for name, node in doc['network']['nodes'].items():
            if name[0] in 'PQ':
                node['asn'] = q if name[0] == 'Q' else 65000
        outputs = frontend.Outputs(loads=True, recovery=True)
        run, controller = ask(doc, paths, {'gold': 1}, outputs=outputs)
        pairs = {
            (offer.mesh, controller.name[offer.head], controller.name[offer.tail])
            for asked in controller.asked
            for offer in asked.offers
        }
        assert pairs == set(paths)
        looked_up = {
            row['node']: {route['destination'] for route in row['routes']}
            for row in run.recovery['initial']
        }
        # A border looks up the traffic of the mesh, also if it is alone in its part.
        assert all('T' in routes for routes in looked_up.values())
        seen[q] = volumes(run), run.convergence['stable_from'], looked_up
    assert seen[65000] == seen[65001]
    assert seen[65000][0] == {'one': 4 * 20}


def test_a_site_with_the_as_number_of_another_heads_no_lsp():
    """S and T have one AS number and no link in it, so only the P routers are heads."""
    ends = {'S-P1': ('S', 'P1'), 'P1-P2': ('P1', 'P2'), 'P2-T': ('P2', 'T')}
    ends['cut'] = ends.pop('S-P1')
    doc = two_exits(ends, {'one': ('S', 'T', 8)})
    doc['domains']['wan']['meshes'] = {'gold': {'demands': 'one', 'count': 1, **MESH}}
    paths = {('gold', 'P1', 'P2'): ('P1 P2',)}
    nodes = doc['network']['nodes']
    nodes['S'] |= {'asn': 65100, 'allowas_in': 1, 'switchover': True}
    nodes['T'] |= {'asn': 65100, 'allowas_in': 1}
    run, _ = ask(doc, paths, {'gold': 1})
    # Both links at S are gone, and S notices at 20.
    assert volumes(run) == {'one': 8 * 60000}
    nodes['P1']['switchover'] = True
    with pytest.raises(n.Refused, match='P1: NetLab-Sim does not implement switchover'):
        ask(doc, paths, {'gold': 1})


@pytest.mark.parametrize('by_p2', [0, 1])
def test_lsps_of_different_heads_share_a_full_link_apart(by_p2):
    """P1 and P2 send 5 each to D by E, P3 sends 4 by P9, and P4-P5 has room for 6.
    The three LSPs pass 2 each, whatever their numbers are, and the 2 of P3 are then
    lost on the link that fails."""
    ends = {
        name: tuple(name.split('-'))
        for name in (
            'A-P1',
            'A-P2',
            'A-P3',
            'P1-P4',
            'P2-P4',
            'P3-P4',
            'P4-P5',
            'P5-E',
            'P5-P9',
            'P3-P9',
            'E-D',
        )
    }
    doc = two_exits({**ends, 'cut': ('P9', 'D')}, {'one': ('A', 'D', 14)})
    doc['questions']['loss']['horizon'] = 20
    doc['network']['links']['P4-P5']['capacity'] = 6
    for link in ('P3-P4', 'P5-P9'):
        doc['network']['links'][link]['metric'] = 5
    doc['domains']['wan']['meshes'] = {'gold': {'demands': 'one', 'count': 2, **MESH}}
    by_e = 'P1 P4 P5 E', 'P2 P4 P5 E'
    paths = {('gold', path[:2], 'E'): (path,) for path in by_e}
    paths['gold', 'P3', 'P9'] = ('P3 P4 P5 P9',)
    run, _ = ask(doc, paths, {'gold': 2}, lsps={by_e[1]: (by_p2,)})
    assert volumes(run) == {'one': (14 - 2 - 2) * 20}


def through(doc, mesh, paths, count=1, *, horizon=60, start=None):
    """The run with demand 'one' in tunnels, or with only 'other' in them."""
    members = 'one' if mesh else 'other'
    doc['domains']['wan']['meshes'] = {
        'gold': {'demands': members, 'count': count, **MESH}
    }
    if start is not None:
        doc['demands']['one']['scale'] = {'values': [0, 1], 'every': start}
        doc['domains']['wan']['meshes']['gold']['traffic_matrix'] = 'measured'
    doc['questions']['loss']['horizon'] = horizon
    outputs = frontend.Outputs(delivery=True, loads=True)
    return ask(doc, paths, count={'gold': count}, outputs=outputs)


ONE_EXIT = {('gold', 'R', 'E'): ('R E',)}


@pytest.mark.parametrize('mesh', [False, True])
@pytest.mark.parametrize('swap', [False, True])
@pytest.mark.parametrize(('rate', 'lost'), [(1, 1), (3, 2)])
def test_the_name_of_a_link_decides_no_tie_beyond_a_tunnel(mesh, swap, rate, lost):
    """E has two equal routes to D. The odd unit goes by B, whose name sorts first,
    whether the traffic reached E in a tunnel or not, and is lost beyond B."""
    ends = {'R-E': 'RE', 'zz' if swap else 'aa': 'EB', 'mm': 'EC'}
    ends |= {'cut': 'BD', 'C-D': 'CD'}
    doc = two_exits(ends, {'one': ('R', 'D', rate), 'other': ('R', 'E', 1)})
    run, _ = through(doc, mesh, ONE_EXIT)
    assert volumes(run) == {'one': lost * 60, 'other': 0}


# -- loops -------------------------------------------------------------------------


def closing(controller):
    """The directions that close a loop, with the time and the units lost there."""
    return {
        (place, where.link, where.from_): [(i.start, i.end, i.value) for i in intervals]
        for (place, where, cause, _), intervals in located(controller.study).items()
        if cause == 'loop'
    }


@pytest.mark.parametrize('mesh', [False, True])
@pytest.mark.parametrize(
    ('exit_', 'rate', 'slow', 'start', 'horizon', 'volume', 'loop', 'downtime'),
    [
        # E sends 2 of 3 to B. They are lost beyond it until 80 and come back
        # from B until 91, when E has a new table.
        ('C', 3, None, None, 60000, 2 * 91, (80, 91, 2), 91),
        # E keeps its table, so the unit for B comes back until the end. The one
        # that goes by A, whose name sorts first, is never lost.
        ('A', 2, 'E', None, 10000, 10000, (80, 10000, 1), 10000),
        # No other loss hides the loop.
        ('A', 2, None, 80, 91, 11, (80, 91, 1), 11),
    ],
)
def test_traffic_that_returns_to_the_end_of_its_tunnel_is_lost(
    mesh, exit_, rate, slow, start, horizon, volume, loop, downtime
):
    ends = {'R-E': 'RE', 'aa': 'EB', 'mm': 'E' + exit_, 'cut': 'BD', 'ok': exit_ + 'D'}
    demands = {'one': ('R', 'D', rate), 'other': ('R', 'E', 1)}
    doc = two_exits(ends, demands, slow=slow)
    run, controller = through(doc, mesh, ONE_EXIT, horizon=horizon, start=start)
    assert volumes(run) == {'one': volume, 'other': 0}
    assert closing(controller) == {('in', 'aa', 'B'): [loop]}
    assert run.loads[0].loop_intervals == (loop[:2],)
    assert {
        row['demand']: row['duration'] for row in run.downtime if row['demand'] == 'one'
    } == {'one': downtime}


@pytest.mark.parametrize('mesh', [False, True])
def test_a_router_splits_what_comes_in_a_tunnel_and_beside_it(mesh):
    """S sends one unit to E, and one to R, whose way out is a tunnel to E. Of the
    two, E sends one to B and one to C."""
    ends = {'R-E': 'RE', 'S-R': 'SR', 'S-E': 'SE'}
    ends |= {'E-B': 'EB', 'E-C': 'EC', 'cut': 'BD', 'C-D': 'CD'}
    demands = {'one': ('S', 'D', 2), 'other': ('R', 'E', 1)}
    doc = two_exits(ends, demands)
    run, _ = through(doc, mesh, ONE_EXIT)
    assert volumes(run) == {'one': 60, 'other': 0}


# -- what it refuses ---------------------------------------------------------------


def refusal(doc, **options):
    options.setdefault('controller', lambda request: ())
    with pytest.raises(n.Refused) as error:
        frontend.run(n.ask(n.build_model(doc), 'loss'), **options)
    (row,) = error.value.refusals
    return row


def test_a_question_with_tunnels_needs_a_controller():
    row = refusal(document(), controller=None)
    assert row.elements == ('wan',) and 'use `netlab run`' in row.message


@pytest.mark.parametrize(
    ('path_', 'value', 'message'),
    [
        (('domains', 'wan', 'meshes', 'gold', 'admission'), 'controlled', 'admission'),
        (('domains', 'wan', 'forwarding', 'admission'), 'controlled', 'admission'),
        (('network', 'nodes', 'R', 'switchover'), True, 'R: .*switchover: true'),
    ],
)
def test_what_it_does_not_run_is_refused(path_, value, message):
    doc = document()
    place = doc
    for key in path_[:-1]:
        place = place[key]
    place[path_[-1]] = value
    with pytest.raises(n.Refused, match=message):
        frontend.run(n.ask(n.build_model(doc), 'loss'), controller=lambda request: ())


def test_maintenance_beside_meshes_needs_open_r():
    doc, _ = long_ring()
    question = doc['questions']['loss']
    del question['failures']
    question['maintenance'] = ['work']
    work = {'select': {'links': 'A0-A8'}, 'duration': 10, 'phases': []}
    doc['maintenance'] = {'work': work}
    row = refusal(doc)
    assert (row.rule, row.elements) == ('not-implemented', ('work',))
    assert row.message == (
        'work: maintenance beside meshes needs Open/R as the IGP: write '
        'routing: open_r, or igp: open_r under routing: bgp'
    )


@pytest.mark.parametrize(
    ('failure', 'fact', 'other'),
    [('R-P1', 'local_repair', 'P1-E1'), ('P1-E1', 'switchover', 'R-P1')],
)
def test_the_fact_that_decides_must_be_written(failure, fact, other):
    doc = cut(failure)
    del doc['network']['nodes']['R'][fact]
    bound = n.build_model(doc)
    row = refusal(doc, controller=Controller(bound))
    assert row.rule == 'missing-fact' and row.elements == ('R',)
    assert f'write {fact}' in row.message
    # The other failure does not depend on it.
    doc = cut(other)
    del doc['demands']['x1'], doc['network']['nodes']['R'][fact]
    ask(doc)


@pytest.mark.parametrize(
    ('change', 'message'),
    [
        (lambda t: n.Tunnel(t.mesh, t.head, t.tail, t.links[::-1], (0,)), 'not a path'),
        (lambda t: n.Tunnel(t.mesh, t.head, t.tail, t.links[:1], (0,)), 'no offer'),
        (lambda t: n.Tunnel('iron', t.head, t.tail, t.links, (0,)), 'no offer'),
        (lambda t: n.Tunnel(t.mesh, t.head, t.tail, t.links, ()), 'numbers of its own'),
        (
            lambda t: n.Tunnel(t.mesh, t.head, t.tail, t.links, (1, 1)),
            'numbers of its own',
        ),
        *(
            (
                lambda t, number=number: n.Tunnel(
                    t.mesh, t.head, t.tail, t.links, (number,)
                ),
                'LSP numbers from 0 to 1',
            )
            for number in (2, -1, True, 0.5)
        ),
        (lambda t: n.Tunnel(t.mesh, t.head, t.tail, t.links[:1] * 3, (0,)), 'twice'),
    ],
)
def test_an_answer_that_cannot_be_installed_is_an_error(change, message):
    bound = n.build_model(document())
    good = Controller(bound)

    def controller(request):
        first, *rest = good(request)
        return [change(first), *rest]

    with pytest.raises(ValueError, match=message):
        frontend.run(n.ask(bound, 'loss'), controller=controller)


def test_an_error_of_the_callback_reaches_the_caller():
    def controller(request):
        raise LookupError('no paths today')

    with pytest.raises(LookupError, match='no paths today'):
        frontend.run(n.ask(n.build_model(document()), 'loss'), controller=controller)


def test_a_controller_that_does_not_settle_leaves_no_baseline(monkeypatch):
    monkeypatch.setattr(_tunnels, '_ROUNDS', 1)
    bound = n.build_model(document())
    request = n.ask(bound, 'loss')
    result = frontend.run(request, controller=Controller(bound))
    (run,) = result.studies[0].runs
    assert run.run['status'] == 'incomplete_baseline'
    assert run.run['reason'] == (
        'the controller kept changing the tunnels before time zero'
    )


def test_a_table_does_not_hold_tunnels():
    run, _ = ask(document(), outputs=frontend.Outputs(tables_at=(0,)))
    assert run.tables_at == ({'instant': 0, 'reason': 'unsupported_capture_action'},)


def open_r_cut(failure, **question):
    doc = cut(failure, **question)
    doc['domains']['wan']['forwarding']['igp'] = 'open_r'
    return doc


@pytest.mark.parametrize('decision, head', [(10, 82), (200, 282)])
@pytest.mark.parametrize('hold', [0, 1000])
def test_open_r_holds_both_loopbacks_until_withdrawal(decision, head, hold):
    doc = open_r_cut('E1')
    doc['domains']['wan'].update(decision_delay=decision, route_delete_delay=hold)
    run, _ = ask(doc)
    # R gets both publications at 22 and computes at 32. P2 gets them
    # at 21 and 22 and computes at 42. Only IP needs P2's new BGP route.
    assert volumes(run) == {
        'x1': 10 * (hold + head + 10),
        'gold': 40 * (hold + head),
        'bulk': 40 * (hold + head),
    }


def test_controller_uses_published_maximum_during_flooding():
    doc = open_r_cut('P1-E1', controller_phase=20)
    doc['network']['links']['P1-E1']['metric'] = {'P1': 5, 'E1': 6}
    run, controller = ask(doc)
    first = controller.asked[0]
    link = controller.link['P1', 'E1']
    assert [edge.metric for edge in first.topology if edge.link == link] == [6, 6]
    assert volumes(run)['gold'] == 20 * 31070


def test_an_isolated_router_cannot_hide_a_cut_in_the_rest_of_the_domain():
    doc = document(horizon=120000)
    doc['domains']['wan']['forwarding']['igp'] = 'open_r'
    doc['network']['links']['P1-E2'] = {
        'ends': ['P1', 'E2'],
        'metric': 16,
        'delay': 1,
        'capacity': 200,
    }
    cuts = {'P1-E1': 0, 'P2-E1': 0, 'P1-E2': 5000}
    doc['failures'] = {name: {'links': name, 'effect': 'down'} for name in cuts}
    doc['questions']['loss']['outages'] = [
        {'failures': name, 'start': start} for name, start in cuts.items()
    ]
    paths = PATHS | {('gold', 'R', 'E2'): ('R P2 E2', 'R P1 E2')}
    run, controller = ask(doc, paths)
    link = controller.link['P1', 'E2']
    assert link not in {e.link for e in controller.asked[-1].topology}
    assert volumes(run)['gold'] == 40 * 1082 + 20 * (31050 - 5000)


@pytest.mark.parametrize('phase, cycle', [(20, 2), (21, 1), (22, 1)])
def test_controller_sees_the_publishing_router_before_the_first_flood_hop(phase, cycle):
    doc = open_r_cut('R-P1', controller_phase=phase)
    run, controller = ask(doc)
    # P1 publishes at 21. E1 receives the publication at 22.
    changed = controller.asked[-1]
    assert changed.cycle == cycle
    assert controller.link['R', 'P1'] not in {e.link for e in changed.topology}
    assert volumes(run)['gold'] == 20 * 20


def test_controller_reads_soft_costs_only_after_publication():
    doc, paths = long_ring()
    wan = doc['domains']['wan']
    wan['forwarding']['routing'] = 'open_r'
    wan.update(controller_period=2000, drain={'soft': {'metric': 100}})
    question = doc['questions']['loss']
    del question['failures']
    question.update(controller_phase=500, maintenance=['work'])
    doc['maintenance'] = {
        'work': {
            'select': {'links': 'A0-A8', 'from': 'A0'},
            'phases': [{'drain': 'soft'}],
            'duration': 4000,
            'order': [],
        }
    }
    _, controller = ask(doc, paths, {'gold': 1})
    link = controller.link['A0', 'A8']
    assert [
        (r.cycle, [e.metric for e in r.topology if e.link == link])
        for r in controller.asked
    ] == [(0, [1, 1]), (2, [101, 101]), (4, [1, 1])]


def test_rebooted_egress_waits_for_both_ibgp_paths_before_reopening():
    doc = document(horizon=100000)
    doc['domains']['wan']['forwarding']['igp'] = 'open_r'
    doc['network']['links']['P1-E1']['capacity'] = 200
    doc['failures'] = {'off': {'nodes': 'E1', 'effect': 'down'}}
    doc['questions']['loss']['outages'] = [{'failures': 'off', 'start': 0, 'end': 5000}]
    run, controller = ask(doc)
    # E1 has no neighbours at 30 s. The rest of the domain still has E2.
    assert controller.link['P2', 'E2'] in {e.link for e in controller.asked[1].topology}
    # E1 can reach R at 61583. R can reach E1 at 61585. Two hops, one
    # decision and one FIB update later R sends to E1, without tunnels.
    assert volumes(run)['gold'] == 40 * (1082 + 91050 - 61647)


@pytest.mark.parametrize('bgp', [False, True])
@pytest.mark.parametrize('igp', ['shortest_paths', 'open_r'])
@pytest.mark.parametrize(
    'ends', [('destination',), ('source',), ('source', 'destination')]
)
def test_disabled_endpoints_excuse_both_mesh_and_ip_traffic(bgp, igp, ends):
    if bgp:
        doc, paths = cut('X'), PATHS
        doc['domains']['wan']['forwarding']['igp'] = igp
    else:
        doc, paths = long_ring()
        doc['domains']['wan']['forwarding']['routing'] = igp
    demand = doc['demands']['gold']
    doc['failures'] = {end: {'nodes': demand[end], 'effect': 'down'} for end in ends}
    question = doc['questions']['loss']
    del question['failures']
    question['outages'] = [{'failures': end, 'start': 0} for end in ends]
    run, _ = ask(doc, paths, outputs=frontend.Outputs(delivery=True))
    assert volumes(run) == dict.fromkeys(doc['demands'], 0)
    assert all(row['excused'] for row in run.delivery)


def test_planned_shutdown_names_the_broken_tunnel():
    doc, paths = long_ring()
    wan = doc['domains']['wan']
    wan['forwarding']['routing'] = 'open_r'
    wan.update(controller_period=2000, drain={'soft': {'metric': 100}})
    question = doc['questions']['loss']
    del question['failures']
    question.update(controller_phase=500, maintenance=['work'])
    doc['maintenance'] = {
        'work': {
            'select': {'links': 'A0-A8'},
            'duration': 4000,
            'phases': [{'drain': 'soft'}, {'after': 10, 'effect': 'down'}],
        }
    }
    row, _ = ask(doc, paths, {'gold': 1})
    assert [(e['instant'], e['cause']) for e in events(row, 'tunnel_down')] == [
        (10, {'link': 'A0-A8'})
    ]


def test_reads_that_change_nothing_do_not_delay_convergence():
    run, controller = ask(document(horizon=200000))
    # Six reads fall into the run. Each finds the network of the first one.
    assert len(controller.asked) == 1
    assert run.run['status'] == 'converged'
    assert run.convergence == {'stable_from': 0}


def test_controller_reads_the_new_rate_on_both_directions_after_installation():
    doc = document(campaigns=['up'])
    doc['domains']['wan']['forwarding']['igp'] = 'open_r'
    doc['maintenance'] = {'tune': dict(duration=4000, phases=[])}
    doc['campaigns'] = {
        'up': dict(
            select={'links': 'R-P1'},
            set={'capacity': 300},
            start=1,
            via=['tune'],
            stages=[dict(first='100%', order=['name'])],
        )
    }
    _, controller = ask(doc)
    row = controller.link['R', 'P1']
    assert [
        (call.cycle, [edge.capacity for edge in call.topology if edge.link == row])
        for call in controller.asked
    ] == [(0, [200, 200]), (1, [300, 300])]


@pytest.mark.parametrize('meet', [None, False, True])
def test_a_ring_of_full_links_settles_from_nothing_carried(meet):
    # One LSP each over YZX, ZYX and XZY, where X, Y and Z take 3, 2 and 1 units.
    # Nothing arrives. If d0 delivered a unit, that state would keep itself too, and
    # rounds that start from the full load end there. A loop of other traffic between
    # U and V changes nothing in the ring, nowhere near it or with M1-M2, a full link
    # after the ring, in common.
    rooms, paths, demands, links = {'X': 3, 'Y': 2, 'Z': 1}, {}, {}, {}
    for name, way, rate in (('d0', 'YZX', 3), ('d1', 'ZYX', 1), ('d2', 'XZY', 3)):
        hops = [f'{name}-in', *(x + end for x in way for end in '12')]
        hops += [*(['M1', 'M2'] if meet else []), f'{name}-out']
        demands[name] = {'source': hops[0], 'destination': hops[-1], 'rate': rate}
        paths[name, hops[0], hops[-1]] = (' '.join(hops),)
        for a, b in zip(hops, hops[1:], strict=False):
            room = rooms[a[0]] if a[0] == b[0] and a[0] in rooms else 1000
            links[f'{a}-{b}'] = {'ends': [a, b], 'metric': 1, 'capacity': room}
            links[f'{a}-{b}']['delay'] = 1
    doc = document(horizon=1000)
    if meet is not None:
        doc = cut('V-G', horizon=1000)
        ways = ('S-M1', 1), ('M1-M2', 1), ('M2-U', 1), ('U-V', 1), ('V-G', 1)
        for name, metric in (*ways, ('U-W', 4), ('W-G', 3)):
            room = {'M1-M2': 5}.get(name, 1000)
            links[name] = {'ends': name.split('-'), 'metric': metric, 'capacity': room}
            links[name]['delay'] = 1
    nodes = {node: dict(FACTS) for wire in links.values() for node in wire['ends']}
    if meet is not None:
        nodes['U'] |= {'fib_update_time': 500, 'local_repair': False}
    doc['network'] = {'nodes': nodes, 'links': links}
    ringed = tuple(demands)
    if meet is not None:
        demands['other'] = {'source': 'S', 'destination': 'G', 'rate': 5}
    doc['demands'] = demands
    doc['domains']['wan'] = {
        'nodes': '**',
        'spf_delay': 10,
        'controller_delay': 1000,
        'forwarding': {'routing': 'shortest_paths', 'admission': 'none'},
        'meshes': {name: {'demands': name, 'count': 1, **MESH} for name in ringed},
    }
    outputs = frontend.Outputs(delivery=True)
    run, _ = ask(doc, paths, dict.fromkeys(ringed, 1), outputs=outputs)
    rows = [row for row in run.delivery if row['leaf']['demand'] in ringed]
    assert {(row['leaf']['demand'], row['delivered']) for row in rows} == {
        (name, 0) for name in ringed
    }
    looped = [
        row['leaf']['demand'] for row in run.delivery if dict(row['loss']).get('loop')
    ]
    assert set(looped) == (set() if meet is None else {'other'})
