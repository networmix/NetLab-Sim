"""Tunnels and their controller in model time questions.

Times are in milliseconds, volumes in Gb/s x ms. A port notices a failure in 20,
a decision and an SPF run take 10, a new table takes 50. The controller reads
every 30000, and a router has its answer 1000 later. The paths that it answers
with are written below by hand.
"""

import copy
import os

import pytest

if os.environ.get('NETLAB_SIM_REQUIRE_MODEL'):
    import netlab_model as n
else:
    n = pytest.importorskip('netlab_model')

from netlab_sim import _tunnels, frontend  # noqa: E402
from tests.adapters.test_time_loss_series import balance_errors  # noqa: E402

pytestmark = pytest.mark.skipif(
    not hasattr(n, 'TunnelController'), reason='NetLab-Model does not read controllers'
)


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

    def __init__(self, bound, paths=PATHS, count=None):
        self.model, self.paths, self.asked = bound, paths, []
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
            left = self.count[offer.mesh]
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
                    tunnels.append(n.Tunnel(*ends, links, 1))
        return tunnels

    def offers(self, request):
        return {
            (offer.mesh, self.name[offer.head], self.name[offer.tail]): offer.rate
            for offer in request.offers
            if offer.rate
        }


def ask(doc, paths=PATHS, count=None, *, outputs=None, **options):
    if outputs is None:
        outputs = frontend.Outputs(loads=True)
    bound = n.build_model(doc)
    request = n.ask(bound, 'loss')
    controller = Controller(bound, paths, count)
    result = frontend.run(request, controller=controller, outputs=outputs, **options)
    (study,) = n.attach(bound, request, result).studies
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
        'period': 30000, 'delay': 1000, 'phase': 30000, 'mode': 'worst',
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
    assert later.topology == healthy.topology
    assert controller.offers(later) == {
        ('gold', 'R', 'E2'): 40,
        ('bulk', 'R', 'E2'): 40,
    }


def test_the_controller_is_asked_only_when_something_has_changed():
    run, controller = ask(document())
    assert len(controller.asked) == 1
    assert run.events == () and run.convergence['start'] == 0
    assert volumes(run) == {'x1': 0, 'gold': 0, 'bulk': 0}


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
    assert sorted(map(path, cycle['removed'])) == [
        ('wan/gold', 'E1', 'R', 'P1-E1 R-P1'),
        ('wan/gold', 'R', 'E1', 'R-P1 P1-E1'),
    ]
    assert sorted(map(path, cycle['added'])) == [
        ('wan/gold', 'E1', 'R', 'P2-E1 P1-P2 R-P1'),
        ('wan/gold', 'R', 'E1', 'R-P1 P1-P2 P2-E1'),
    ]
    assert run.convergence == {'start': 31050, 'last_fib_update': 31050}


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


def test_a_router_that_restarts_waits_for_the_next_cycle():
    """X sends to R by way of E1, which is off from 0 to 5000."""
    doc = document(horizon=100000)
    del doc['demands']['bulk'], doc['demands']['x1']
    del doc['domains']['wan']['meshes']['bulk'], doc['network']['links']['E2-X']
    doc['demands']['gold'].update(source='X', destination='R')
    doc['failures'] = {'off': {'nodes': 'E1', 'effect': 'down'}}
    doc['questions']['loss']['outages'] = [
        {'failures': 'off', 'start': 0, 'end': 5000},
    ]
    run, controller = ask(doc)
    assert [request.cycle for request in controller.asked] == [0]
    (cycle,) = events(run, 'tunnels_installed')
    assert (cycle['cycle'], cycle['instant'], cycle['removed']) == (1, 31050, ())
    assert [path(tunnel)[1:] for tunnel in cycle['added']] == [
        ('E1', 'R', 'P1-E1 R-P1'),
        ('E1', 'R', 'P2-E1 R-P2'),
    ]
    assert volumes(run) == {'gold': 40 * 31050}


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


def test_a_path_too_long_for_one_list_is_installed_in_two_steps():
    """Without BGP a mesh joins the ends of its demands. A path of eight links
    needs a second list on the way. The head follows when that one is there."""
    doc, paths = long_ring()
    run, _ = ask(doc, paths, {'gold': 1})
    assert volumes(run) == {'gold': 40 * 31100, 'x1': 10 * 80}
    (cycle,) = events(run, 'tunnels_installed')
    assert cycle['instant'] == 31100
    assert len(cycle['added'][0]['links']) == 8


def test_the_second_list_goes_when_nothing_needs_it():
    doc, paths = long_ring()
    del doc['questions']['loss']['failures']
    doc['questions']['loss'].update(
        horizon=130000, outages=[{'failures': 'cut', 'start': 0, 'end': 40000}]
    )
    run, _ = ask(doc, paths, {'gold': 1})
    assert [e['instant'] for e in events(run, 'tunnels_installed')] == [31100, 61050]
    assert volumes(run)['gold'] == 40 * 31100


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
        (lambda t: n.Tunnel(t.mesh, t.head, t.tail, t.links[::-1], 1), 'not a path'),
        (lambda t: n.Tunnel(t.mesh, t.head, t.tail, t.links[:1], 1), 'no offer'),
        (lambda t: n.Tunnel('iron', t.head, t.tail, t.links, 1), 'no offer'),
        (lambda t: n.Tunnel(t.mesh, t.head, t.tail, t.links, 0), 'positive weight'),
        (lambda t: n.Tunnel(t.mesh, t.head, t.tail, t.links[:1] * 3, 1), 'twice'),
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
