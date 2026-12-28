"""Lossy placement and settled forwarding share traffic at the same granularity."""

from fractions import Fraction
from itertools import combinations
from random import Random

import pytest

from netlab_sim.frontend import Outputs, run
from tests.adapters.test_model_frontend import (
    model_document,
    n,
    requires_netgraph,
    with_fault,
)

pytestmark = requires_netgraph


def compare(doc, *, capture=False, mesh=False):
    from ngraph.analysis.flow_results import Outputs as PlacementOutputs
    from ngraph.frontend import run as place

    placement_question = {'type': 'placement', 'demands': '**'}
    if 'failures' in doc['questions']['time']:
        placement_question['failures'] = doc['questions']['time']['failures']
    doc['questions']['placement'] = placement_question
    model = n.build_model(doc)
    request = n.ask(model, 'placement')
    static = place(request, workers=1, outputs=PlacementOutputs(loads=True))
    (placement,) = static.studies
    time_request = n.ask(model, 'time')
    options = {}
    tunnels_placed = []
    if mesh:
        from ngraph.frontend import place_tunnels

        def controller(call):
            tunnels = place_tunnels(time_request, call.topology, call.offers)
            tunnels_placed.extend(tunnels)
            return tunnels

        options = {'controller': controller, 'repeatable_controller': True}
    timed = run(
        time_request,
        outputs=Outputs(
            delivery=True,
            loads=True,
            tables_at=(Fraction(1, 2),) if capture else (),
        ),
        **options,
    )
    if mesh:
        assert {number for tunnel in tunnels_placed for number in tunnel.lsps} >= {0, 1}
    (time,) = timed.studies
    assert timed.q == static.q
    q = timed.q
    links = request.network.link_rows
    demand_names = model.demands.address(request.demands.rows)
    for i, (row, directions) in enumerate(zip(time.runs, timed.native[0], strict=True)):
        assert placement.status[i] == 'ok'
        assert row.run['status'] == 'converged'
        stable = row.convergence['stable_from']
        horizon = row.covered[1]
        assert row.delivery is not None
        leaves = {}
        for reading in row.delivery:
            start, end = reading['interval']
            if end <= stable:
                continue
            key = reading['leaf']['demand'], reading['leaf']['expansion']
            loss = reading['loss']
            value = (
                reading['offered'],
                reading['delivered'],
                reading['excused'],
                loss.get('capacity', 0),
                sum(x for k, x in loss.items() if k != 'capacity'),
            )
            assert leaves.setdefault(key, value) == value, (key, start, end)
        fields = 'offered', 'delivered', 'excused', 'lost_capacity', 'lost_path'
        expected = {
            (demand_names[leaf.demand], leaf.expansion): tuple(
                int(placement.leaf_amounts[f][i, j]) * q for f in fields
            )
            for j, leaf in enumerate(placement.leaves)
        }
        observed = {k: leaves.get(k, (0,) * len(fields)) for k in expected}
        assert observed == expected
        assert leaves.keys() <= expected.keys()
        assert tuple(map(sum, zip(*observed.values(), strict=True))) == tuple(
            sum(map(int, getattr(placement, f)[i])) * q for f in fields
        )
        expected_loads = {}
        assert placement.from_a is not None and placement.from_b is not None
        for j, (wire, a, b) in enumerate(
            zip(links, request.network.a, request.network.b, strict=True)
        ):
            link = model.links.addresses[int(wire)]
            first, second = (model.nodes.addresses[int(node)] for node in (a, b))
            expected_loads[link, first, second] = int(placement.from_a[i, j]) * q
            expected_loads[link, second, first] = int(placement.from_b[i, j]) * q
        actual_loads = dict(directions)
        assert {k: actual_loads.get(k, 0) for k in expected_loads} == expected_loads
        assert actual_loads.keys() <= expected_loads.keys()
        if capture:
            assert row.tables_at is not None
            (snapshot,) = row.tables_at
            assert snapshot['instant'] >= stable and snapshot['instant'] < horizon
            results = n.build_results(
                {'results': {'snapshot': time.records[snapshot['table']]}}
            )
            replay = place(
                n.ask(model, 'replay', results=results),
                workers=1,
                outputs=PlacementOutputs(loads=True),
            ).studies[0]
            for field in fields:
                assert (
                    replay.leaf_amounts[field][0].tolist()
                    == placement.leaf_amounts[field][i].tolist()
                )
            for field in ('from_a', 'from_b'):
                assert (
                    getattr(replay, field)[0].tolist()
                    == getattr(placement, field)[i].tolist()
                )
    return placement


@pytest.mark.parametrize('resolution', [1, 1 / 1024])
def test_pairwise_leaf_competes_with_other_demands(resolution):
    doc = model_document(
        ('A-B', 'B-C'),
        capacity=1,
        horizon=1,
        fib=0,
        resolution=resolution,
        demands={
            'a-single': {'source': 'A', 'destination': 'C', 'rate': 1},
            'm-local': {'source': 'B', 'destination': 'C', 'rate': 1},
            'z-pair': {
                'source': 'A',
                'destination': ['B', 'C'],
                'rate': 2,
                'mode': 'pairwise',
            },
        },
    )
    placement = compare(doc, capture=True)
    if resolution == 1:
        assert placement.leaf_amounts['delivered'][0].tolist() == [1, 0, 0, 0]


def test_pairs_with_one_name_compete_individually():
    doc = model_document(
        ('A-B', 'B-C', 'C-D'),
        capacity=2,
        horizon=1,
        fib=0,
        demands={
            'cross': {
                'source': ['A', 'B'],
                'destination': ['C', 'D'],
                'rate': 4,
                'mode': 'pairwise',
            }
        },
    )
    doc['network']['links']['C-D']['capacity'] = 1
    assert compare(doc).leaf_amounts['delivered'][0].tolist() == [1, 1, 0, 0]


def test_refusal_names_a_demand_once_for_multiple_contending_leaves():
    doc = model_document(
        ('A-B', 'B-C'),
        capacity=1,
        demands={
            'pair': {
                'source': 'A',
                'destination': ['B', 'C'],
                'rate': 2,
                'mode': 'pairwise',
            }
        },
    )
    doc['domains']['net']['forwarding']['admission'] = 'controlled'
    request = n.ask(n.build_model(doc), 'time')
    with pytest.raises(n.Refused) as exc:
        run(request)
    (issue,) = exc.value.refusals
    assert issue.elements == ('A-B (A, B)', 'A', 'pair')
    assert 'demands pair of priority' in issue.message


def test_grouped_leaves_use_the_tree_order_before_source_order():
    doc = model_document(
        ('A-B', 'B-C'),
        capacity=1,
        horizon=1,
        fib=0,
        demands={
            'grouped': {
                'source': 'A',
                'mode': 'pairwise',
                'rate': 2,
                'destination': {'nodes': ['B', 'C'], 'group_by': 'attrs.rank'},
            }
        },
    )
    doc['network']['nodes']['B']['attrs'] = {'rank': 2}
    doc['network']['nodes']['C']['attrs'] = {'rank': 1}
    compare(doc, capture=True)


def test_weighted_forwarding_and_priorities_share_a_partial_bundle():
    doc = model_document(
        ('A-B', 'A-C', 'B-D', 'C-D'),
        capacity=3,
        horizon=1,
        fib=0,
        demands={
            'pair': {
                'source': 'A',
                'destination': ['B', 'D'],
                'rate': 6,
                'mode': 'pairwise',
                'priority': 0,
            },
            'first': {'source': 'A', 'destination': 'D', 'rate': 2, 'priority': -1},
            'last': {'source': 'B', 'destination': 'D', 'rate': 2, 'priority': 1},
        },
    )
    links = doc['network']['links']
    doc['physical'] = {
        'west': {},
        'east': {},
        'p': {'ends': ['west', 'east']},
        'q': {'ends': ['west', 'east']},
    }
    doc['network']['nodes']['A']['location'] = 'west'
    doc['network']['nodes']['B']['location'] = 'east'
    links['A-B']['capacity'] = 4
    links['A-B']['via'] = {'p': 1, 'q': 1}
    doc['failures'] = {'cut': {'physical': 'p'}}
    doc['questions']['time']['failures'] = ['cut']
    doc['domains']['net']['forwarding'].update(
        allocation='weighted',
        edge_weights='weights',
        weights={
            'weights': {
                'entries': [
                    {'router': node, 'link': link, 'value': 3 if link == 'A-B' else 1}
                    for link, spec in links.items()
                    for node in spec['ends']
                ]
            }
        },
    )
    compare(doc)


def small_graph(seed):
    rng = Random(seed)
    nodes = list('ABCDEF'[: rng.randint(4, 6)])
    tree = {(nodes[rng.randrange(i)], node) for i, node in enumerate(nodes[1:], 1)}
    edges = [
        f'{u}-{v}'
        for u, v in combinations(nodes, 2)
        if (u, v) in tree or rng.randrange(2)
    ]
    doc = model_document(
        edges,
        horizon=1,
        fib=0,
        resolution=(1 if seed % 2 else 1 / 1024),
        demands={
            'sample': {
                'source': rng.sample(nodes, rng.randint(2, len(nodes) - 1)),
                'destination': rng.sample(nodes, rng.randint(2, len(nodes) - 1)),
                'mode': 'pairwise',
                'rate': rng.randint(8, 24),
            },
            'pairs': {
                'source': '**',
                'destination': '**',
                'mode': 'pairwise',
                'rate': 5 * len(nodes) * (len(nodes) - 1),
            },
        },
    )
    for link in doc['network']['links'].values():
        link.update(capacity=rng.randint(2, 8), metric=rng.randint(1, 3))
    return rng, doc, tree, edges


@pytest.mark.parametrize('seed', range(12))
def test_settled_matches_placement_on_small_congested_graphs(seed):
    _, doc, tree, edges = small_graph(seed)
    if len(edges) > len(tree):
        with_fault(doc, next(e for e in edges if tuple(e.split('-')) not in tree))
    assert compare(doc).lost_capacity[0].sum() > 0


@pytest.mark.parametrize('seed', range(4))
def test_settled_matches_placement_through_lsps(seed):
    rng, doc, _, _ = small_graph(seed)
    domain = doc['domains']['net']
    domain.update(controller_period=5, controller_delay=0.5, spf_delay=0.1)
    domain['meshes'] = {
        'te': {
            'demands': '**',
            'routing': 'centralized_te',
            'admission': 'none',
            'count': rng.randint(2, 4),
        }
    }
    doc['questions']['time']['horizon'] = 20
    assert compare(doc, mesh=True).lost_capacity[0].sum() > 0


@pytest.mark.parametrize('seed', [0, 2, 9, 10])
def test_settled_matches_placement_in_ring_topologies(seed):
    rng = Random(seed)
    nodes = 'ABCDEFG'[: rng.randint(4, 7)]
    links = [f'{u}-{v}' for u, v in zip(nodes, nodes[1:] + nodes[:1], strict=True)]
    doc = model_document(
        links,
        horizon=1,
        fib=0,
        resolution=rng.choice([1, 0.5, 1 / 64]),
        demands={
            f'd{i}': {
                'source': rng.sample(list(nodes), rng.randint(2, len(nodes) - 1)),
                'destination': rng.sample(list(nodes), rng.randint(2, len(nodes) - 1)),
                'mode': 'pairwise',
                'rate': rng.randint(20, 40),
            }
            for i in range(2)
        },
    )
    for link in doc['network']['links'].values():
        link['capacity'] = rng.randint(1, 4)
    assert compare(doc).lost_capacity[0].sum() > 0


def test_combined_leaf_shares_before_its_sources_in_both_engines():
    from ngraph.analysis.flow_results import Outputs as PlacementOutputs
    from ngraph.frontend import run as place

    from tests.runtime.test_flow_lane import G, ip, topology

    doc = model_document(
        ('A-C', 'B-C', 'C-D'),
        capacity=2,
        demands={
            'a': {
                'source': ['A', 'B'],
                'destination': 'D',
                'mode': 'combine',
                'rate': 8,
            },
            'b': {'source': 'C', 'destination': 'D', 'rate': 8},
        },
    )
    for name in ('A-C', 'B-C'):
        doc['network']['links'][name]['capacity'] = 10
    doc['questions']['placement'] = {'type': 'placement', 'demands': '**'}
    model = n.build_model(doc)
    request = n.ask(model, 'placement')
    (static,) = place(request, workers=1, outputs=PlacementOutputs(loads=True)).studies

    net, _, links, _ = topology(('AC', 'BC', 'CD'), capacity=2)
    for name in ('AC', 'BC'):
        links[name].configure(capacity=10 * G)
    net.add_demand('a.z', 'A', ip('D'), 4 * G, claim='a')
    net.add_demand('a.a', 'B', ip('D'), 4 * G, claim='a')
    net.add_demand('b', 'C', ip('D'), 8 * G)
    net.converge()
    report = net.placement
    assert report is not None
    a, b, separate = (
        int(report.demands[name].delivered) // G for name in ('a.z', 'a.a', 'b')
    )
    assert (a, b, separate) == (1, 0, 1)
    assert [a + b, separate] == static.leaf_amounts['delivered'][0].tolist()
    assert static.from_a is not None and static.from_b is not None
    assert static.from_a[0].tolist() == [
        int(report.carried[links[link].edge(link[0])]) // G
        for link in ('AC', 'BC', 'CD')
    ]
    assert static.from_b[0].tolist() == [0, 0, 0]
