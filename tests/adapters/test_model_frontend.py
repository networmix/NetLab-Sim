"""Time questions on the installed model contract."""

import json
import multiprocessing
import os
import pickle
import random
import re
import subprocess
import sys
import tomllib
from dataclasses import replace
from fractions import Fraction
from importlib import import_module
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path

import pytest

if os.environ.get('NETLAB_SIM_REQUIRE_MODEL'):
    import netlab_model as n
else:
    n = pytest.importorskip('netlab_model')

from netlab_sim import frontend  # noqa: E402
from netlab_sim.frontend import Outputs, run  # noqa: E402

DIAMOND = ('A-B', 'A-C', 'B-D', 'C-D')
requires_netgraph = pytest.mark.skipif(
    find_spec('ngraph') is None, reason='recorded-table replay requires NetGraph'
)


def install(site, module, version, *requires):
    """Lay out what pip leaves of a wheel, with a link to the package under test."""
    info = site / f'{module}-{version}.dist-info'
    info.mkdir()
    name = module.replace('_', '-')
    lines = ['Metadata-Version: 2.4', f'Name: {name}', f'Version: {version}']
    lines += [f'Requires-Dist: {requirement}' for requirement in requires]
    (info / 'METADATA').write_text('\n'.join(lines) + '\n')
    (info / 'RECORD').write_text(f'{module}/__init__.py,,\n')
    (site / module).symlink_to(Path(import_module(module).__file__).parent)


NEEDED = 'netlab-model<0.8,>=0.7.2; extra == "model"'


def test_run_refuses_a_model_of_another_version(monkeypatch, tmp_path):
    install(tmp_path, 'netlab_sim', '0.99.0', NEEDED)
    install(tmp_path, 'netlab_model', '0.8')
    monkeypatch.syspath_prepend(tmp_path)
    with pytest.raises(ValueError) as caught:
        # The request of another Model can lack any field, so none is read before.
        run(object())
    assert str(caught.value) == (
        'NetLab-Sim 0.99.0 requires NetLab-Model >=0.7.2,<0.8, and '
        "0.8 is installed. Run `pip install 'netlab-sim[model]'`"
    )


def test_run_refuses_a_model_that_cannot_compare_versions(monkeypatch):
    monkeypatch.delattr(n, 'version_mismatch')
    with pytest.raises(ValueError, match=r"too old.*pip install 'netlab-sim\[model\]'"):
        run(object())


def test_the_bounds_of_the_model_have_the_form_that_run_reads():
    project = tomllib.loads((Path(__file__).parents[2] / 'pyproject.toml').read_text())[
        'project'
    ]
    (needed,) = project['optional-dependencies']['model']
    assert re.fullmatch(r'netlab-model>=\d+(\.\d+)*,<\d+(\.\d+)*', needed)


def targets(*, nodes=(), links=(), edges=()):
    return {
        'nodes': nodes,
        'links': tuple({'link': link} for link in links),
        'edges': edges,
    }


def hard_drain(*nodes):
    return {'drained': {'hard': targets(nodes=nodes), 'soft': targets()}}


def source_case(*, links=(), causes=(), **weight):
    """A published source case that takes only whole links down."""
    return {
        'down': {'nodes': [], 'links': [{'link': link} for link in links], 'edges': []},
        'drop': {'nodes': [], 'links': [], 'edges': []},
        'circuits': [],
        'causes': list(causes),
        **weight,
    }


def projected_studies(model, answer):
    (published,) = n.project_answers(
        model, (answer,), versions={'netlab-sim': version('netlab-sim')}
    )['answers']
    return published['result']['studies']


def _document_value(value):
    return str(value) if isinstance(value, Fraction) else dict(value)


def time_runs(request, **options):
    """Every run of a time request, in study and run order."""
    return tuple(row for study in run(request, **options).studies for row in study.runs)


def terminal_loads(request, **options):
    """Each run's last covered loads by ``(link, from, to)``, in study and run order."""
    return tuple(
        dict(loads) for study in run(request, **options).native for loads in study
    )


def leaf(demand, expansion=0):
    return {'demand': demand, 'expansion': expansion}


def model_document(
    links=DIAMOND,
    *,
    demands=None,
    capacity=11,
    time='s',
    horizon=0.1,
    fib=0.05,
    detection=0,
    repair=False,
    resolution=1,
):
    nodes = set(node for link in links for node in link.split('-')[:2])
    return {
        'units': {'resolution': resolution, 'time': time},
        'network': {
            'nodes': {
                node: {
                    'detection_time': detection,
                    'fib_update_time': fib,
                    'local_repair': repair,
                }
                for node in sorted(nodes)
            },
            'links': {
                link: {'ends': link.split('-')[:2], 'capacity': capacity, 'metric': 1}
                for link in links
            },
        },
        'domains': {
            'net': {
                'nodes': '**',
                'spf_delay': 0,
                'forwarding': {'routing': 'shortest_paths', 'admission': 'none'},
            },
        },
        'demands': demands
        if demands is not None
        else {
            'd': {'source': 'A', 'destination': 'D', 'rate': 10},
        },
        'questions': {
            'time': {'type': 'loss_over_time', 'demands': '**', 'horizon': horizon},
            'replay': {
                'type': 'placement',
                'demands': '**',
                'forwarding': {'table': 'snapshot'},
            },
        },
    }


def passing(kind, member, delay):
    return {
        'silent': {
            kind: member,
            'require': {'min_passing': '100%'},
            'for': delay,
            'phases': [{'drain': 'hard'}],
        }
    }


def with_fault(doc, link, effect='down'):
    doc['failures'] = {'cut': {'links': link, 'effect': effect}}
    doc['questions']['time']['failures'] = ['cut']
    return doc


def answer_replay(model, request):
    from ngraph.frontend import run as run_static

    return n.attach(model, request, run_static(request))


def replay(model_path, snapshot_path):
    """The worker reads only plain documents; no live Sim or bound model crosses."""
    model = n.read_model(model_path)
    request = n.ask(model, 'replay', results=n.read_results(snapshot_path))
    (study,) = answer_replay(model, request).studies
    rows = study.load_rows(0, request.network.link_rows)
    loads = {(item.link, item.from_, item.to): item.value for item in rows}
    return tuple(study.value('delivered', 0)), loads


@requires_netgraph
@pytest.mark.parametrize(
    'unit,horizon,install,after,volume',
    [('s', 0.1, 0.05, 0.06, Fraction(1, 4)), ('ms', 100, 50, 60, 250)],
)
def test_e1_post_event_tables_and_spawned_replay(
    tmp_path, unit, horizon, install, after, volume
):
    doc = model_document(time=unit, horizon=horizon, fib=install)
    doc['failures'] = {'B-D': {'links': 'B-D', 'effect': 'down'}}
    doc['questions']['time']['failures'] = ['B-D']
    original = n.build_model(doc)
    path = tmp_path / 'model.yaml'
    path.write_text(n.write_model(original))
    model = n.read_model(path)
    request = n.ask(model, 'time')
    assert request.solver == 'netlab-sim'
    outputs = Outputs(delivery=True, tables_at=(0, after))
    horizon, install, after = (
        Fraction(str(horizon)),
        Fraction(str(install)),
        Fraction(after),
    )
    result = run(request, outputs=outputs)
    assert result.token is request.token and result.q == 1
    (supplied,) = result.studies
    control, cut = supplied.runs
    assert (control.context['case'], control.context['control']) == (0, True)
    assert (cut.context['case'], cut.context.get('control')) == (1, None)
    assert (
        cut.context['question'],
        cut.context['study'],
        cut.context['model']['digest'],
    ) == (
        'time',
        'B-D',
        n.view_digest(model),
    )
    period = (0, horizon)
    assert cut.covered == period
    assert cut.run == {
        'covered': period,
        'horizon': horizon,
        'quiet_time': 0,
        'precision': Fraction(1, 1000),
        'time_unit': unit,
        'rate_unit': 'Gb/s',
        'status': 'converged',
        'requested_tables': (0, after),
    }
    leaf = {'demand': 'd', 'expansion': 0}
    assert cut.loss == ({'period': period, 'leaf': leaf, 'volume': volume},)
    assert cut.downtime == (
        {'period': period, 'demand': 'd', 'duration': Fraction(install)},
    )
    assert cut.delivery == (
        {
            'interval': (0, install),
            'leaf': leaf,
            'offered': 10,
            'delivered': 5,
            'excused': 0,
            'loss': {'down': 5},
        },
        {
            'interval': (install, horizon),
            'leaf': leaf,
            'offered': 10,
            'delivered': 10,
            'excused': 0,
            'loss': {},
        },
    )
    assert cut.peak == {
        'utilization': Fraction(10, 11),
        'start': install,
        'directions': ({'link': 'A-C', 'from': 'A'}, {'link': 'C-D', 'from': 'C'}),
    }
    assert cut.convergence == {'stable_from': install, 'last_fib_update': install}
    assert cut.events == (
        {
            'instant': 0,
            'position': 1,
            'element': {'link': 'B-D'},
            'kind': 'failed',
            'cause': {'kind': 'case', 'failure': 'B-D'},
            'change': {'down': targets(links=('B-D',))},
        },
    )

    answer = n.attach(model, request, result)
    (study,) = answer.studies
    assert study.value('lost', 1) == volume
    assert study.value('downtime', 1) == (Fraction(install),)
    assert study.value('peak', 1) == Fraction(10, 11)
    assert study.value('stable_from', 1) == install
    assert study.runs[1].peak == cut.peak
    full = tmp_path / 'time.json'
    full.write_text(
        json.dumps(
            {
                'time_runs': [row.record() for row in study.runs],
                'results': study.records,
            },
            default=_document_value,
        )
    )
    assert n.read_results(full).time_studies == answer.studies

    tasks = []
    for index, (captured, instant) in enumerate(
        zip(study.runs[1].tables_at, (0, after), strict=True)
    ):
        assert captured['instant'] == instant
        target = tmp_path / f'capture-{index}.json'
        target.write_text(
            json.dumps(
                {
                    'results': {'snapshot': study.records[captured['table']]},
                },
                default=_document_value,
            )
        )
        tasks.append((path, target))
    with multiprocessing.get_context('spawn').Pool(1) as pool:
        values = pool.starmap_async(replay, tasks).get(timeout=15)
    assert tuple(delivered for delivered, _ in values) == ((5,), (10,))
    for (_, loads), expected in zip(
        values, ((5, 5, 0, 5), (0, 10, 0, 10)), strict=True
    ):
        assert loads == {
            (link, sender, peer): got if sender == link[0] else 0
            for link, got in zip(DIAMOND, expected, strict=True)
            for sender, peer in (link.split('-'), link.split('-')[::-1])
        }
    no_capture = run(request, outputs=Outputs(delivery=True)).studies[0].runs[-1]
    assert (
        no_capture.loss,
        no_capture.downtime,
        no_capture.peak,
        no_capture.convergence,
    ) == (
        cut.loss,
        cut.downtime,
        cut.peak,
        cut.convergence,
    )
    assert no_capture.tables_at is None


@pytest.mark.parametrize('bad', [-0.01, 0.1, float('inf'), float('nan'), True, 0])
def test_capture_offset_refusal(bad):
    request = n.ask(n.build_model(model_document()), 'time')
    assert (
        time_runs(request, outputs=Outputs(tables_at=(0, 0.01)))[0].tables_at[1][
            'instant'
        ]
        == 0.01
    )
    with pytest.raises(ValueError, match=r'outputs\.tables_at\[1\]'):
        run(request, outputs=Outputs(tables_at=(0, bad)))


@pytest.mark.parametrize(
    'effect,after,down,detail',
    [
        ('down', 10, Fraction(1, 20), 'down'),
        ('drop', 5, Fraction(1, 10), 'drop'),
    ],
)
def test_local_repair_observes_carrier_but_not_silent_drop(effect, after, down, detail):
    doc = with_fault(
        model_document(fib=0.2, detection=0.05, repair=True), 'A-B', effect
    )
    request = n.ask(n.build_model(doc), 'time')
    cut = time_runs(request, outputs=Outputs(delivery=True))[-1]
    assert (cut.delivery[0]['delivered'], cut.delivery[-1]['delivered']) == (5, after)
    assert cut.delivery[0]['loss'] == {detail: 5}
    assert cut.downtime[0]['duration'] == down
    assert cut.loss[0]['volume'] == 5 * down
    assert 'last_fib_update' not in cut.convergence


def test_model_time_splits_a_pairwise_offer_and_refuses_a_pool():
    doc = model_document(
        demands={
            'd': {
                'source': 'A',
                'destination': ['B', 'C', 'D'],
                'rate': 12,
                'mode': 'pairwise',
            }
        }
    )
    request = n.ask(n.build_model(doc), 'time')
    (row,) = time_runs(request, outputs=Outputs(delivery=True))
    assert [
        (item['leaf'], item['offered'], item['delivered']) for item in row.delivery
    ] == [(leaf('d', 0), 4, 4), (leaf('d', 1), 4, 4), (leaf('d', 2), 4, 4)]

    doc['demands']['d']['mode'] = 'combine'
    request = n.ask(n.build_model(doc), 'time')
    with pytest.raises(n.Refused) as exc:
        run(request)
    (refusal,) = exc.value.refusals
    assert refusal.elements == ('d',)
    assert str(exc.value) == (
        'write mode: pairwise to replay a demand with several leaves on one end'
    )


@pytest.mark.parametrize('count', [63, 64, 65, 128])
def test_model_time_installs_every_equal_cost_exit(count):
    links = tuple(f'A-B-{i:03d}' for i in range(count))
    doc = model_document(
        links,
        capacity=1,
        fib=0,
        horizon=3,
        demands={
            'ab': {'source': 'A', 'destination': 'B', 'rate': count},
            'ba': {'source': 'B', 'destination': 'A', 'rate': count},
        },
    )
    crossing = count == 65
    offsets = (0, 1, 2) if crossing else (0,)
    if crossing:
        doc['failures'] = {'cut': {'links': links[0]}}
        doc['questions']['time']['outages'] = [
            {'failures': 'cut', 'start': 1, 'end': 2},
        ]
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    result = run(request, outputs=Outputs(delivery=True, tables_at=offsets))
    (study,) = n.attach(model, request, result).studies
    (row,) = study.runs
    assert row.run['status'] == 'converged'
    assert row.covered == (0, 3)
    assert dict(result.native[0][0]) == {
        (link, sender, peer): 1 for link in links for sender, peer in ('AB', 'BA')
    }

    intervals = ((0, 1), (1, 2), (2, 3)) if crossing else ((0, 3),)
    delivery = []
    for (start, end), capture in zip(intervals, row.tables_at, strict=True):
        assert capture['instant'] == start
        active = links[1:] if crossing and start == 1 else links
        table = study.records[capture['table']]
        assert {
            (entry['node'], entry['destination']): entry['next_hops']
            for entry in table['forwarding']
            if entry['node'] != entry['destination']
        } == {
            (sender, peer): tuple({'link': link, 'weight': 1} for link in active)
            for sender, peer in ('AB', 'BA')
        }
        shortfall = count - len(active)
        delivery.extend(
            {
                'interval': (start, end),
                'leaf': leaf(name),
                'offered': count,
                'delivered': len(active),
                'excused': 0,
                'loss': {'capacity': shortfall} if shortfall else {},
            }
            for name in ('ab', 'ba')
        )
    assert row.delivery == tuple(delivery)
    assert row.loss == tuple(
        {'period': (0, 3), 'leaf': leaf(name), 'volume': int(crossing)}
        for name in ('ab', 'ba')
    )
    assert row.downtime == tuple(
        {'period': (0, 3), 'demand': name, 'duration': int(crossing)}
        for name in ('ab', 'ba')
    )


@pytest.fixture
def self_pair_document():
    return model_document(
        ('A-B',),
        horizon=1,
        demands={
            'd': {'source': 'A', 'destination': 'B', 'rate': 2},
            'local': {'source': 'A', 'destination': 'A', 'rate': 10},
        },
    )


def test_model_time_with_a_self_pair_matches_the_routed_demand_alone(
    self_pair_document,
):
    control_doc = {
        **self_pair_document,
        'demands': {'d': self_pair_document['demands']['d']},
    }
    outputs = Outputs(delivery=True, tables_at=(0,))
    (control,) = time_runs(n.ask(n.build_model(control_doc), 'time'), outputs=outputs)
    model = n.build_model(self_pair_document)
    request = n.ask(model, 'time')
    assert request.pairs.reasons == (None, 'self_pair')
    answer = n.attach(model, request, run(request, outputs=outputs))
    (study,) = answer.studies
    (row,) = study.runs
    assert row.run == control.run
    assert row.delivery == control.delivery
    assert row.delivery[0]['delivered'] == 2
    assert row.loss == control.loss
    assert row.downtime == (
        *control.downtime,
        {'period': (0, 1), 'demand': 'local', 'duration': 0},
    )
    (capture,) = row.tables_at
    snapshot = study.records[capture['table']]
    assert snapshot['offers']['rows'] == (
        {'demand': 'd', 'expansion': 0, 'sources': ({'node': 'A', 'units': 2},)},
    )


@requires_netgraph
def test_model_time_replay_discards_self_pair(self_pair_document):
    model = n.build_model(self_pair_document)
    request = n.ask(model, 'time')
    (study,) = n.attach(
        model, request, run(request, outputs=Outputs(tables_at=(0,)))
    ).studies
    (row,) = study.runs
    (capture,) = row.tables_at
    snapshot = study.records[capture['table']]
    replay_request = n.ask(
        model, 'replay', results=n.build_results({'results': {'snapshot': snapshot}})
    )
    (replayed,) = answer_replay(model, replay_request).studies
    assert tuple(replayed.value('delivered', 0)) == (2, 0)
    assert tuple(replayed.value('lost_capacity', 0)) == (0, 0)
    assert tuple(replayed.value('lost_path', 0)) == (0, 0)
    assert replayed.account('discarded') == [0, 10]


def test_model_time_with_only_a_self_pair_has_no_placed_traffic():
    doc = model_document(
        ('A-B',),
        horizon=1,
        demands={'local': {'source': 'A', 'destination': 'A', 'rate': 2**53 + 1}},
    )
    doc['network']['nodes'].pop('B')
    doc['network']['links'].clear()
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    assert request.pairs.reasons == ('self_pair',)
    result = run(request, outputs=Outputs(delivery=True, tables_at=(0,)))
    (study,) = n.attach(model, request, result).studies
    (row,) = study.runs
    assert row.run['status'] == 'converged'
    assert row.covered == (0, 1)
    assert row.delivery == row.loss == ()
    assert row.downtime == ({'period': (0, 1), 'demand': 'local', 'duration': 0},)
    assert row.peak is None
    assert row.tables_at == ({'instant': 0, 'reason': 'no_forwarding'},)
    assert not study.records
    assert result.native == (((),),)


@requires_netgraph
def test_parallel_wires_have_separate_identities_and_weighted_shares(tmp_path):
    links = ('A-B-blue', 'A-B-gold')
    doc = model_document(
        links, demands={'d': {'source': 'A', 'destination': 'B', 'rate': 5}}
    )
    request = n.ask(n.build_model(doc), 'time')
    (equal,) = terminal_loads(request)
    assert equal == {
        (links[0], 'A', 'B'): 3,
        (links[1], 'A', 'B'): 2,
        (links[0], 'B', 'A'): 0,
        (links[1], 'B', 'A'): 0,
    }
    doc['domains']['net']['forwarding'].update(
        allocation='weighted',
        edge_weights='weights',
        weights={
            'weights': {
                'entries': [
                    {'router': node, 'link': link, 'value': weight}
                    for node in ('A', 'B')
                    for link, weight in zip(links, (1, 3), strict=True)
                ]
            },
        },
    )
    model = n.build_model(doc)
    result = run(n.ask(model, 'time'), outputs=Outputs(tables_at=(0,)))
    ((weighted,),) = result.native
    # Highest averages: gold, gold, blue (wins the tie), gold, gold.
    assert dict(weighted) == {
        (links[0], 'A', 'B'): 1,
        (links[1], 'A', 'B'): 4,
        (links[0], 'B', 'A'): 0,
        (links[1], 'B', 'A'): 0,
    }
    ((capture,),) = (row.tables_at for row in result.studies[0].runs)
    snapshot = result.studies[0].records[capture['table']]
    path = tmp_path / 'model.yaml'
    path.write_text(n.write_model(model))
    table = tmp_path / 'snapshot.json'
    table.write_text(json.dumps({'results': {'snapshot': snapshot}}))
    delivered, loads = replay(path, table)
    assert delivered == (5,)
    assert loads == dict(weighted)
    sent = snapshot['forwarding'][0]
    assert sent['next_hops'] == [
        {'link': links[0], 'weight': 1},
        {'link': links[1], 'weight': 3},
    ]

    cut_doc = with_fault(doc, links[0])
    cut_request = n.ask(n.build_model(cut_doc), 'time')
    cut = time_runs(cut_request, outputs=Outputs(delivery=True))[-1]
    assert tuple(row['delivered'] for row in cut.delivery) == (4, 5)
    assert terminal_loads(cut_request)[-1][(links[1], 'A', 'B')] == 5


def test_binding_capacity_counts_whole_quanta_per_demand():
    doc = model_document(
        ('A-B',),
        capacity=5,
        resolution=0.5,
        demands={
            name: {'source': 'A', 'destination': 'B', 'rate': 3} for name in ('a', 'b')
        },
    )
    result = run(n.ask(n.build_model(doc), 'time'), outputs=Outputs(delivery=True))
    ((row,),) = (study.runs for study in result.studies)
    assert result.q == Fraction(1, 2)
    assert row.delivery == tuple(
        {
            'interval': (0, Fraction(1, 10)),
            'leaf': leaf(name),
            'offered': 3,
            'delivered': Fraction(5, 2),
            'excused': 0,
            'loss': {'capacity': Fraction(1, 2)},
        }
        for name in ('a', 'b')
    )
    assert tuple(item['volume'] for item in row.loss) == (Fraction(1, 20),) * 2
    assert dict(result.native[0][0]) == {('A-B', 'A', 'B'): 5, ('A-B', 'B', 'A'): 0}
    assert row.peak == {
        'utilization': 1,
        'start': 0,
        'directions': ({'link': 'A-B', 'from': 'A'},),
    }


@requires_netgraph
def test_converged_clos_matches_independent_static_table_and_hand_loads(tmp_path):
    leaves, spines = 'ABCD', 'XY'
    links = tuple(f'{a}-{b}' for a in leaves for b in spines)
    traffic = [('A', 'B', 8), ('B', 'D', 6), ('C', 'A', 4), ('D', 'C', 2)]
    demands = {
        f'{a}{b}': {'source': a, 'destination': b, 'rate': amount}
        for a, b, amount in traffic
    }
    doc = model_document(links, demands=demands, capacity=100)
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (row,) = time_runs(request, outputs=Outputs(delivery=True))
    path = tmp_path / 'model.yaml'
    path.write_text(n.write_model(model))
    hops = []
    for dest in leaves:
        for node in leaves + spines:
            record = {'node': node, 'domain': 'net', 'destination': dest}
            if node == dest:
                record['action'] = 'receive'
            else:
                record['next_hops'] = [
                    {'link': link}
                    for link in (
                        (f'{dest}-{node}',)
                        if node in spines
                        else tuple(f'{node}-{spine}' for spine in spines)
                    )
                ]
            hops.append(record)
    table = tmp_path / 'static.json'
    table.write_text(
        json.dumps(
            {
                'results': {
                    'snapshot': {
                        'model': {'digest': n.view_digest(model)},
                        'forwarding': hops,
                    }
                },
            }
        )
    )
    static_demand, static_loads = replay(path, table)
    assert tuple(d['delivered'] for d in row.delivery) == static_demand == (8, 6, 4, 2)
    outbound = dict(A=4, B=3, C=2, D=1)
    inbound = dict(A=2, B=4, C=1, D=3)
    expected = {
        (f'{leaf}-{spine}', a, b): amount
        for leaf in leaves
        for spine in spines
        for a, b, amount in (
            (leaf, spine, outbound[leaf]),
            (spine, leaf, inbound[leaf]),
        )
    }
    assert terminal_loads(request)[0] == static_loads == expected


def test_only_binding_controlled_admission_is_refused():
    doc = model_document(
        ('A-B',),
        capacity=11,
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': 10}},
    )
    doc['domains']['net']['forwarding']['admission'] = 'controlled'
    good = n.ask(n.build_model(doc), 'time')
    assert time_runs(good)[0].loss[0]['volume'] == 0
    doc['network']['links']['A-B']['capacity'] = 9
    request = n.ask(n.build_model(doc), 'time')
    with pytest.raises(n.Refused) as exc:
        run(request)
    (issue,) = exc.value.refusals
    assert (issue.rule, issue.message, issue.elements, issue.places[0].key_path) == (
        'not-implemented',
        'NetLab-Sim cannot limit traffic, which admission: controlled requires here: '
        'demands d of priority 0 exceed the capacity left on A-B (A, B) from A. '
        'Write admission: none to send the whole offer',
        ('A-B (A, B)', 'A', 'd'),
        ('network', 'links', 'A-B', 'capacity'),
    )


def test_a_refusal_names_the_failure_of_its_run():
    doc = model_document(
        ('A-B', 'A-C', 'C-B', 'C-D'),
        capacity=11,
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': 10}},
    )
    doc['domains']['net']['forwarding']['admission'] = 'controlled'
    # Only the cut of A-B sends the demand over the small link.
    doc['network']['links']['C-B']['capacity'] = 9
    doc['failures'] = {'any': {'links': '**', 'any': 1}}
    doc['questions']['time']['failures'] = 'any'
    request = n.ask(n.build_model(doc), 'time')
    assert len(request.studies[0].time_runs) > 3
    for call in (run, frontend.check_request):
        with pytest.raises(frontend.RunRefused) as exc:
            call(request)
        for error in (exc.value, pickle.loads(pickle.dumps(exc.value))):
            (cause,) = error.causes
            assert cause == {
                'failure': 'any',
                'effect': 'down',
                'element': {'link': 'A-B'},
            }
            assert error.refusals[0].message.startswith(
                "With 'A-B' failed: NetLab-Sim cannot limit traffic"
            )


def test_an_overload_before_the_failure_does_not_name_it():
    # The fifth draw offers more than A-B carries, and C-D has nothing to do with it.
    doc = model_document(
        ('A-B', 'C-D'),
        capacity=10,
        demands={
            'd': {
                'source': 'A',
                'destination': 'B',
                'rate': 8,
                'scale': {'mean': 1, 'distribution': 'lognormal', 'sigma': 0.45},
            }
        },
    )
    doc['domains']['net']['forwarding']['admission'] = 'controlled'
    with_fault(doc, 'C-D')
    doc['questions']['time'].update(iterations=20, seed=1)
    request = n.ask(n.build_model(doc), 'time')
    assert request.run_amounts(0, 4)[0] > 10
    for call in (run, frontend.check_request):
        with pytest.raises(n.Refused) as exc:
            call(request)
        assert type(exc.value) is n.Refused
        assert exc.value.refusals[0].message.startswith('NetLab-Sim cannot limit')


def test_only_a_refusal_that_the_failure_causes_names_it(monkeypatch):
    place = n.Place('model.yaml')
    rows = (
        n.Refusal('missing-fact', 'Write a time', (place,)),
        n.Refusal('rule-refused', 'Write a weight', (place,)),
    )

    def refuse(*_):
        raise n.Refused(rows)

    monkeypatch.setattr(frontend.ModelNetwork, 'check_repair', refuse)
    request = n.ask(n.build_model(with_fault(model_document(), 'A-B')), 'time')
    with pytest.raises(frontend.RunRefused) as exc:
        run(request)
    assert [row.message for row in exc.value.refusals] == [
        'Write a time',
        "With 'A-B' failed: Write a weight",
    ]


def test_a_written_default_changes_nothing_and_another_tie_break_is_refused():
    plain, written = model_document(), model_document()
    forwarding = written['domains']['net']['forwarding']
    forwarding['tie_break'] = 'fewer_hops'
    plain, asked = (n.ask(n.build_model(doc), 'time') for doc in (plain, written))
    assert terminal_loads(asked) == terminal_loads(plain)
    forwarding['tie_break'] = 'higher_capacity'
    with pytest.raises(n.Refused, match=r"option tie_break='higher_capacity'"):
        run(n.ask(n.build_model(written), 'time'))


def test_change_at_horizon_is_not_counted():
    doc = with_fault(model_document(horizon=0.05), 'B-D')
    cut = time_runs(n.ask(n.build_model(doc), 'time'))[-1]
    assert cut.covered == (0, Fraction(1, 20))
    assert cut.run['status'] == 'deadline_exceeded'
    assert cut.convergence == {}
    assert cut.peak == {
        'utilization': Fraction(5, 11),
        'start': 0,
        'directions': (
            {'link': 'A-B', 'from': 'A'},
            {'link': 'A-C', 'from': 'A'},
            {'link': 'C-D', 'from': 'C'},
        ),
    }
    assert cut.loss[0]['volume'] == Fraction(1, 4)
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (study,) = n.attach(model, request, run(request)).studies
    assert study.value('lost', 1) == Fraction(1, 4)
    assert study.value('peak', 1) == Fraction(5, 11)
    assert study.value('downtime', 1) == (Fraction(1, 20),)
    assert study.runs[1].convergence == {'reason': 'deadline_exceeded'}


@pytest.mark.parametrize('spf_delay', [0, 0.02])
def test_missing_fib_update_time_is_one_refusal(spf_delay):
    doc = with_fault(model_document(), 'A-B')
    doc['domains']['net']['spf_delay'] = spf_delay
    for node in doc['network']['nodes'].values():
        del node['fib_update_time']
    with pytest.raises(n.Refused) as exc:
        run(n.ask(n.build_model(doc), 'time'))
    (issue,) = exc.value.refusals
    assert (issue.rule, issue.message) == (
        'missing-fact',
        "Write fib_update_time on 'A'",
    )
    assert [place.key_path for place in issue.places] == [
        ('network', 'nodes', 'A', 'fib_update_time')
    ]


def test_only_a_group_of_refusals_becomes_a_refusal(monkeypatch):
    first, second = (n.Refusal('missing-fact', text) for text in ('first', 'second'))
    refused = ExceptionGroup('inner', [n.Refused([first]), n.Refused([second])])
    raised = ExceptionGroup('outer', [n.Refused([first]), refused])

    def fail(*args, **kwargs):
        raise raised

    monkeypatch.setattr('netlab_sim.frontend._run_one', fail)
    request = n.ask(n.build_model(model_document()), 'time')
    with pytest.raises(n.Refused) as exc:
        run(request)
    assert exc.value.refusals == (first, second)
    raised = ExceptionGroup('outer', [refused, RuntimeError('a defect')])
    with pytest.raises(ExceptionGroup) as group:
        run(request)
    assert group.value is raised


@pytest.mark.parametrize('missing', ['spf_delay', 'fib_update_time', 'local_repair'])
def test_timing_fact_is_needed_for_its_effect_not_for_healthy_initialization(missing):
    doc = model_document(fib=0.2, detection=0.01)
    if missing == 'spf_delay':
        del doc['domains']['net']['spf_delay']
    elif missing == 'fib_update_time':
        for node in doc['network']['nodes'].values():
            del node['fib_update_time']
    else:
        del doc['network']['nodes']['A']['local_repair']
    assert time_runs(n.ask(n.build_model(doc), 'time'))[0].loss[0]['volume'] == 0
    cut = n.ask(n.build_model(with_fault(doc, 'A-B')), 'time')
    with pytest.raises(n.Refused) as exc:
        run(cut)
    (issue,) = exc.value.refusals
    assert (issue.rule, issue.places[0].key_path[-1]) == ('missing-fact', missing)
    assert issue.elements == (('net',) if missing == 'spf_delay' else ('A',))
    if missing == 'local_repair':
        assert issue.message == (
            'A: a next hop has failed while others remain. Write local_repair: true '
            'if the router moves to them when it detects the failure, false if it '
            'waits for routing'
        )


def test_nonzero_spf_and_fib_are_separate_from_detection():
    doc = with_fault(model_document(horizon=0.5, fib=0.2, detection=0.05), 'A-B')
    doc['domains']['net']['spf_delay'] = 0.05
    cut = time_runs(n.ask(n.build_model(doc), 'time'))[-1]
    # Detection at .05, computation at .10 and FIB at .30. Five units are lost until then.
    install = Fraction(3, 10)
    assert cut.loss[0]['volume'] == 5 * install
    assert cut.downtime[0]['duration'] == install
    assert cut.convergence == {'stable_from': install, 'last_fib_update': install}


def test_overlapping_outages_apply_one_effective_case_at_each_instant():
    doc = model_document(horizon=0.2, fib=0.01)
    doc['failures'] = {
        'drop': {'links': 'A-B', 'effect': 'drop'},
        'cut': {'links': 'A-B'},
    }
    question = doc['questions']['time']
    question['outages'] = [
        {'failures': 'drop', 'start': 0, 'end': 0.1},
        {'failures': 'cut', 'start': 0, 'end': 0.05},
    ]
    outputs = Outputs(delivery=True)
    (row,) = time_runs(n.ask(n.build_model(doc), 'time'), outputs=outputs)
    cut = {
        'cause': {'failure': 'cut', 'effect': 'down', 'element': {'link': 'A-B'}},
        'interval': (0, Fraction(1, 20)),
    }
    drop = {
        'cause': {'failure': 'drop', 'effect': 'drop', 'element': {'link': 'A-B'}},
        'interval': (0, Fraction(1, 10)),
    }
    assert [
        (e['instant'], e['position'], e['kind'], e['cause'], e.get('change'))
        for e in row.events
    ] == [
        (0, 1, 'outage_start', cut, {'down': targets(links=('A-B',))}),
        (0, 2, 'outage_start', drop, None),
        (
            Fraction(1, 20),
            1,
            'outage_end',
            cut,
            {'down': targets(), 'drop': targets(links=('A-B',))},
        ),
        (Fraction(1, 10), 1, 'outage_end', drop, {'drop': targets()}),
    ]
    assert row.events[1]['batch'] == 1
    first, second = (r for r in row.delivery if r['loss'])
    assert (first['interval'], first['delivered'], first['loss']) == (
        (0, Fraction(1, 100)),
        5,
        {'down': 5},
    )
    assert second['interval'] == (Fraction(3, 50), Fraction(1, 10))
    assert (second['delivered'], second['loss']) == (5, {'drop': 5})
    assert row.loss[0]['volume'] == Fraction(1, 4)
    question['outages'].reverse()
    assert (
        time_runs(n.ask(n.build_model(doc), 'time'), outputs=outputs)[0].events
        == row.events
    )


def test_a_looped_capture_does_not_discard_the_time_measurements():
    doc = model_document(
        horizon=0.3,
        fib=0.2,
        demands={'d': {'source': 'B', 'destination': 'D', 'rate': 10}},
    )
    doc['network']['nodes']['B']['fib_update_time'] = 0.05
    cut = time_runs(
        n.ask(n.build_model(with_fault(doc, 'B-D')), 'time'),
        outputs=Outputs(tables_at=(0, 0.1, 0.25), delivery=True),
    )[-1]
    assert cut.loss[0]['volume'] == Fraction(5, 4)
    assert cut.downtime[0]['duration'] == Fraction(1, 5)
    assert [row['delivered'] for row in cut.delivery] == [0, 5, 10]
    assert [item.get('reason') for item in cut.tables_at] == [None, 'loop', None]
    assert 'table' not in cut.tables_at[1]
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    outputs = Outputs(tables_at=(0, 0.1, 0.25), delivery=True)
    answer = n.attach(model, request, run(request, outputs=outputs))
    (study,) = answer.studies
    assert study.value('lost', 1) == Fraction(5, 4)
    assert study.value('downtime', 1) == (Fraction(1, 5),)
    early, loop, late = study.runs[1].tables_at
    assert early['table'] in study.records and late['table'] in study.records
    assert loop == {'instant': Fraction(0.1), 'reason': 'loop'}
    (published,) = projected_studies(model, answer)
    cut_doc = published['runs'][1]
    assert cut_doc['tables_at'] == [
        {'instant': 0, 'status': 'recorded', 'table': early['table']},
        {'instant': str(Fraction(0.1)), 'status': 'not_replayable', 'reason': 'loop'},
        {'instant': '1/4', 'status': 'recorded', 'table': late['table']},
    ]


@pytest.mark.parametrize('second_start, duration', [(0, 1), (1, 2)])
def test_downtime_counts_a_demand_not_its_individual_leaves(second_start, duration):
    doc = model_document(
        ('A-B', 'A-C'),
        horizon=3,
        fib=0,
        demands={
            'd': {
                'source': 'A',
                'destination': ['B', 'C'],
                'mode': 'pairwise',
                'rate': 10,
            }
        },
    )
    doc['failures'] = {'b': {'links': 'A-B'}, 'c': {'links': 'A-C'}}
    doc['questions']['time']['outages'] = [
        {'failures': 'b', 'start': 0, 'end': 1},
        {'failures': 'c', 'start': second_start, 'end': second_start + 1},
    ]
    (row,) = time_runs(n.ask(n.build_model(doc), 'time'))
    assert row.loss == tuple(
        {'period': (0, 3), 'leaf': leaf('d', i), 'volume': 5} for i in (0, 1)
    )
    assert row.downtime == ({'period': (0, 3), 'demand': 'd', 'duration': duration},)


def test_one_way_and_inert_links_keep_zero_load_rows():
    doc = model_document(
        ('A-B', 'A-B-inert'),
        demands={
            'ab': {'source': 'A', 'destination': 'B', 'rate': 5},
            'ba': {'source': 'B', 'destination': 'A', 'rate': 5},
        },
    )
    doc['network']['links']['A-B']['capacity'] = {'A': 6, 'B': 0}
    doc['network']['links']['A-B-inert']['capacity'] = 0
    request = n.ask(n.build_model(doc), 'time')
    (row,) = time_runs(request, outputs=Outputs(delivery=True))
    assert tuple(reading['delivered'] for reading in row.delivery) == (5, 0)
    assert row.peak == {
        'utilization': Fraction(5, 6),
        'start': 0,
        'directions': ({'link': 'A-B', 'from': 'A'},),
    }
    assert terminal_loads(request) == (
        {
            ('A-B', 'A', 'B'): 5,
            ('A-B', 'B', 'A'): 0,
            ('A-B-inert', 'A', 'B'): 0,
            ('A-B-inert', 'B', 'A'): 0,
        },
    )


@pytest.mark.parametrize('sender, mask', [('A', 1), ('B', 2)])
def test_direction_mask_follows_sim_endpoint_order(sender, mask):
    from netlab_sim._adapter import ModelNetwork
    from netlab_sim._base.core import Environment
    from netlab_sim._loads import LoadCollector
    from netlab_sim._runtime import Simulation

    receiver = 'B' if sender == 'A' else 'A'
    doc = model_document(
        ('A-B',),
        demands={
            'd': {
                'source': sender,
                'destination': receiver,
                'rate': 5,
            }
        },
    )
    doc['network']['links']['A-B']['ends'] = ['B', 'A']
    doc['network']['links']['A-B']['capacity'] = {sender: 6, receiver: 0}
    request = n.ask(n.build_model(doc), 'time')
    adapter = ModelNetwork(request)
    state = Simulation(Environment(), adapter.network.fork()).state
    edges = tuple(adapter.directions(state, all_wires=True))
    assert edges == ((0, ('A-B', 'A', 'B'), mask), (1, ('A-B', 'B', 'A'), mask))
    (capable,) = tuple(adapter.directions(state))
    assert capable == edges[mask - 1]
    report = state.placement
    assert report is not None
    assert tuple(report.capacity) == (6, 6)
    keys = (('A-B', sender, receiver), ('A-B', receiver, sender))
    loads = LoadCollector(('domain', 'net'), keys, 1, Fraction(1))
    loads.start_run()
    loads.measure(0, 5, edges, report)
    assert loads.finish() == (((((0, 5, 5, 6),), ((0, 5, 0, 0),)), (), {}),)


def test_quantize_exact_model_capacity_down_and_offer_up_before_placement():
    doc = model_document(
        ('A-B',),
        capacity=4.875,
        resolution=0.25,
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': 5.125}},
    )
    (row,) = time_runs(
        n.ask(n.build_model(doc), 'time'), outputs=Outputs(delivery=True)
    )
    # Capacity 4.875 is 19.5 quanta of 1/4 and holds 19. The offer 5.125 is
    # 20.5 quanta and needs 21. Two quanta are lost for the 1/10 horizon.
    assert row.delivery == (
        {
            'interval': (0, Fraction(1, 10)),
            'leaf': leaf('d'),
            'offered': Fraction(21, 4),
            'delivered': Fraction(19, 4),
            'excused': 0,
            'loss': {'capacity': Fraction(1, 2)},
        },
    )
    assert row.loss[0]['volume'] == Fraction(1, 20)
    assert row.peak == {
        'utilization': 1,
        'start': 0,
        'directions': ({'link': 'A-B', 'from': 'A'},),
    }


@requires_netgraph
def test_expanded_link_rows_round_trip_with_both_ends(tmp_path):
    doc = model_document(
        ('A-B', 'A-C'),
        demands={
            'ab': {'source': 'A', 'destination': 'B', 'rate': 2},
            'ac': {'source': 'A', 'destination': 'C', 'rate': 3},
        },
    )
    doc['network']['links'] = {'fan': {'ends': ['A', ['B', 'C']], 'capacity': 11}}
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    result = run(request, outputs=Outputs(tables_at=(0,)))
    (study,) = result.studies
    (row,) = study.runs
    (table,) = row.tables_at
    path = tmp_path / 'model.yaml'
    path.write_text(n.write_model(model))
    target = tmp_path / 'table.json'
    target.write_text(
        json.dumps({'results': {'snapshot': study.records[table['table']]}})
    )
    delivered, loads = replay(path, target)
    assert delivered == (2, 3)
    expected = {
        ('fan', 'A', 'B'): 2,
        ('fan', 'A', 'C'): 3,
        ('fan', 'B', 'A'): 0,
        ('fan', 'C', 'A'): 0,
    }
    assert dict(result.native[0][0]) == loads == expected
    assert row.peak == {
        'utilization': Fraction(3, 11),
        'start': 0,
        'directions': ({'link': 'fan', 'from': 'A', 'to': 'C'},),
    }


def test_active_zero_metric_is_refused_at_the_link():
    doc = model_document(
        ('A-B',),
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': 5}},
    )
    assert time_runs(n.ask(n.build_model(doc), 'time'))[0].loss[0]['volume'] == 0
    doc['network']['links']['A-B']['metric'] = 0
    with pytest.raises(n.Refused) as exc:
        run(n.ask(n.build_model(doc), 'time'))
    (issue,) = exc.value.refusals
    assert issue.elements == ('A-B (A, B)',)
    assert issue.places[0].key_path == ('network', 'links', 'A-B', 'metric')


def test_time_result_keeps_each_named_study_and_capture_roster():
    doc = model_document(horizon=100, time='ms', fib=50)
    doc['failures'] = {'left': {'links': 'B-D'}, 'right': {'links': 'C-D'}}
    doc['questions']['time']['failures'] = ['left', 'right']
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    result = run(request, outputs=Outputs(tables_at=(0, 60)))
    first, second = n.attach(model, request, result).studies
    for name, study, link in (('left', first, 'B-D'), ('right', second, 'C-D')):
        assert tuple(row.context['study'] for row in study.runs) == (name, name)
        assert study.value('lost', 1) == 250
        assert study.value('downtime', 1) == (50,)
        assert study.value('stable_from', 1) == 50
        captures = study.runs[1].tables_at
        assert tuple(item['instant'] for item in captures) == (0, 60)
        assert tuple(
            study.records[item['table']]['case']['down'] for item in captures
        ) == (
            ({'links': link},),
            ({'links': link},),
        )
        assert len(study.records) == 4  # two cases and two captures at each
    assert not (first.records.keys() & second.records.keys())
    assert dict(result.native[1][1])[('B-D', 'B', 'D')] == 10


@pytest.mark.parametrize('rate', [2.9802322387695312e-08, 2.980232238769532e-08])
def test_binary_quantum_and_decimal_offers_around_half(tmp_path, rate):
    quantum = 2**-24
    doc = model_document(
        ('A-B',),
        horizon=1,
        resolution=quantum,
        capacity=quantum,
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': rate}},
    )
    mapped = n.build_model(doc)
    source = tmp_path / 'quantum.yaml'
    source.write_text(
        json.dumps(doc).replace(
            '"resolution": 5.960464477539063e-08',
            '"resolution": 0.000000059604644775390625',
        )
    )
    model = n.read_model(source)
    assert n.view_digest(mapped) == n.view_digest(model)
    q = Fraction(1, 2**24)
    for candidate in (model, mapped):
        request = n.ask(candidate, 'time')
        assert request.network.units.resolution == q
        assert request.network.capacity.from_a.value_at(0) == Fraction(
            '5.960464477539063e-08'
        )
        result = run(request, outputs=Outputs(delivery=True))
        assert result.q == q
        (attached,) = n.attach(candidate, request, result).studies
        # NetLab-Model rounds rate times scale up once to whole quanta.
        assert attached.runs[0].delivery == (
            {
                'interval': (0, 1),
                'leaf': {'demand': 'd', 'expansion': 0},
                'offered': q,
                'delivered': q,
                'excused': 0,
                'loss': {},
            },
        )


@pytest.mark.parametrize(
    'intervals, loss, downtime, withdrawal',
    [
        ([(0, 4)], 15, 3, ((3, 'health_phase'), (4, 'health_end'))),
        ([(0, 2), (2, 4)], 15, 3, ((3, 'health_phase'), (4, 'health_end'))),
        ([(0, 2), (1, 4)], 15, 3, ((3, 'health_phase'), (4, 'health_end'))),
        ([(0, 2), (3, 5)], 20, 4, ()),
    ],
)
def test_withdrawal_deadline_is_per_continuous_drop(
    intervals, loss, downtime, withdrawal
):
    doc = model_document(horizon=6, fib=0)
    doc['health'] = passing('nodes', 'B', 3)
    doc['domains']['net']['drain'] = {'hard': 'exclude'}
    # Different authored failure names still target the same originating node.
    doc['failures'] = {
        'blackhole': {'nodes': 'B', 'effect': 'drop'},
        'also-blackhole': {'nodes': 'B', 'effect': 'drop'},
    }
    names = ('blackhole', 'also-blackhole')
    doc['questions']['time']['outages'] = [
        {'failures': names[i], 'start': start, 'end': end}
        for i, (start, end) in enumerate(intervals)
    ]
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (study,) = n.attach(model, request, run(request)).studies
    assert study.value('lost', 0) == loss
    assert study.value('downtime', 0) == (downtime,)
    assert (
        tuple(
            (event['instant'], event['kind'])
            for event in study.runs[0].events
            if event['kind'] in {'health_phase', 'health_end'}
        )
        == withdrawal
    )


@requires_netgraph
@pytest.mark.parametrize(
    'group, group_delay', [('z-other', 5), ('a-other', 5), ('a-other', None)]
)
def test_failure_group_name_and_timer_do_not_change_routing(
    tmp_path, group, group_delay
):
    doc = with_fault(model_document(horizon=20, fib=2), 'B-D')
    doc['domains']['net']['spf_delay'] = 1
    doc['domains'][group] = {'nodes': 'B', 'failure': {}}
    if group_delay is not None:
        doc['domains'][group]['spf_delay'] = group_delay
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (study,) = n.attach(
        model, request, run(request, outputs=Outputs(tables_at=(0, 4)))
    ).studies
    assert study.value('lost', 1) == 5 * (1 + 2)
    assert study.value('downtime', 1) == (3,)
    assert study.value('stable_from', 1) == 3
    record = study.records[study.runs[1].tables_at[1]['table']]
    assert {row['domain'] for row in record['forwarding']} == {'net'}
    path = tmp_path / 'model.yaml'
    path.write_text(n.write_model(model))
    table = tmp_path / 'table.json'
    table.write_text(
        json.dumps({'results': {'snapshot': record}}, default=_document_value)
    )
    assert replay(path, table)[0] == (10,)


@requires_netgraph
@pytest.mark.parametrize('capacity, delivered', [(3, 3), (2.5, 2)])
def test_capacity_rounds_down_in_sim_and_in_its_recorded_replay(
    tmp_path, capacity, delivered
):
    # One link and an offer of 5 at resolution 1: 2.5 holds two whole units.
    doc = model_document(
        ('A-B',),
        capacity=capacity,
        horizon=1,
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': 5}},
    )
    model = n.build_model(doc)
    result = run(n.ask(model, 'time'), outputs=Outputs(delivery=True, tables_at=(0,)))
    (study,) = result.studies
    (row,) = study.runs
    assert (row.delivery[0]['offered'], row.delivery[0]['delivered']) == (5, delivered)
    assert row.loss[0]['volume'] == 5 - delivered
    path = tmp_path / 'model.yaml'
    path.write_text(n.write_model(model))
    table = tmp_path / 'table.json'
    table.write_text(
        json.dumps(
            {'results': {'snapshot': study.records[row.tables_at[0]['table']]}},
            default=_document_value,
        )
    )
    assert replay(path, table)[0] == (delivered,)


@pytest.mark.parametrize(
    'capacity,resolution', [('0.75', '1'), ('0.05', '0.25'), ('0.1', '2')]
)
def test_positive_capacity_below_one_unit_is_refused_at_the_link(capacity, resolution):
    doc = model_document(
        ('A-B',),
        capacity=float(capacity),
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': 5}},
    )
    doc['units']['resolution'] = float(resolution)
    with pytest.raises(n.Refused) as exc:
        run(n.ask(n.build_model(doc), 'time'))
    (issue,) = exc.value.refusals
    assert (issue.rule, issue.elements, issue.places[0].key_path) == (
        'range',
        ('A-B (A, B)',),
        ('network', 'links', 'A-B', 'capacity'),
    )
    assert issue.message == (
        f'A-B (A, B): positive capacity {capacity} is below one unit of the quantum '
        f'{resolution} '
        '(units.resolution)'
    )


def test_capacity_left_below_one_unit_by_a_circuit_cut_is_refused():
    doc = model_document(
        ('A-B',),
        capacity=1.1,
        horizon=1,
        fib=0,
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': 1}},
    )
    doc['physical'] = {
        'here': {},
        'there': {},
        'p': {'ends': ['here', 'there']},
        'q': {'ends': ['here', 'there']},
    }
    for node, site in [('A', 'here'), ('B', 'there')]:
        doc['network']['nodes'][node]['location'] = site
    # Five of eleven circuits survive: 1.1 * 5 / 11 = 0.5 of a unit.
    doc['network']['links']['A-B']['via'] = {'p': 6, 'q': 5}
    doc['failures'] = {'cut': {'physical': 'p'}}
    doc['questions']['time']['failures'] = ['cut']
    with pytest.raises(n.Refused) as exc:
        run(n.ask(n.build_model(doc), 'time'))
    (issue,) = exc.value.refusals
    assert issue.places[0].key_path == ('network', 'links', 'A-B', 'capacity')
    assert 'positive capacity 0.5 is below one unit' in issue.message


def test_the_frontend_exports_public_names():
    assert frontend.__all__ == [
        'ControllerRequest',
        'GateRequest',
        'Outputs',
        'RunRange',
        'RunRefused',
        'TimeRuns',
        'check_request',
        'open_r_timers',
        'run',
    ]


@pytest.mark.parametrize(
    'options, message',
    [
        ({'delivery': 'false'}, r'outputs\.delivery: expected True or False'),
        ({'delivery': 1}, r'outputs\.delivery: expected True or False'),
        ({'tables_at': ''}, r'outputs\.tables_at: expected a sequence'),
        ({'tables_at': '0'}, r'outputs\.tables_at: expected a sequence'),
        ({'tables_at': 0}, r'outputs\.tables_at: expected a sequence'),
        ({'tables_at': (0, True)}, r'outputs\.tables_at\[1\]: expected a finite'),
        ({'tables_at': ('0',)}, r'outputs\.tables_at\[0\]: expected a finite'),
        ({'tables_at': (float('nan'),)}, r'outputs\.tables_at\[0\]'),
    ],
)
def test_outputs_refuse_undecided_values_when_built(options, message):
    with pytest.raises(ValueError, match=message):
        Outputs(**options)


@pytest.mark.parametrize('far', [10**350, Fraction(10**350, 3)])
def test_a_huge_exact_offset_is_refused_by_index_against_the_horizon(far):
    outputs = Outputs(tables_at=(0, far))
    request = n.ask(n.build_model(model_document()), 'time')
    with pytest.raises(
        ValueError,
        match=r'^outputs\.tables_at\[1\]: expected a distinct offset in \[0, horizon\)',
    ):
        run(request, outputs=outputs)


def test_outputs_keep_a_sequence_of_offsets_as_a_tuple():
    outputs = Outputs(delivery=True, tables_at=[0, Fraction(1, 2), 0.25])
    assert outputs.tables_at == (0, Fraction(1, 2), 0.25)
    assert Outputs() == Outputs(delivery=False, tables_at=())


@pytest.mark.parametrize(
    'capacity,lost_circuits,surviving,offer,delivered',
    [
        (3.2999999999999994, 6, 5, 3, 1),
        # Exactly 1.5 units survive and the capacity rounds down to one.
        (3.3, 6, 5, 3, 1),
        # Rounding the remaining capacity to float would land on a whole unit.
        (2.2857142857142856, 1, 7, 2, 1),
        (4.4, 6, 5, 3, 2),
    ],
)
def test_partial_circuit_capacity_rounds_down(
    capacity, lost_circuits, surviving, offer, delivered
):
    doc = model_document(
        ('A-B',),
        capacity=capacity,
        horizon=1,
        fib=0,
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': offer}},
    )
    doc['physical'] = {
        'here': {},
        'there': {},
        'p': {'ends': ['here', 'there']},
        'q': {'ends': ['here', 'there']},
    }
    for node, site in [('A', 'here'), ('B', 'there')]:
        doc['network']['nodes'][node]['location'] = site
    doc['network']['links']['A-B']['via'] = {'p': lost_circuits, 'q': surviving}
    doc['failures'] = {'cut': {'physical': 'p'}}
    doc['questions']['time']['failures'] = ['cut']
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    expected = Fraction(str(capacity)) * surviving / (lost_circuits + surviving)
    assert expected // 1 == delivered
    if lost_circuits == 1:
        assert expected == Fraction(19999999999999999, 10000000000000000)
        assert float(expected) == 2
    case = request.studies[0].cases
    assert n.case_capacities(request.model, request.network, case.circuits[1]) == {
        0: (expected, expected)
    }
    (study,) = n.attach(
        model, request, run(request, outputs=Outputs(delivery=True))
    ).studies
    assert study.runs[0].delivery[0]['delivered'] == offer
    assert study.runs[1].delivery[0]['delivered'] == delivered
    assert study.value('lost', 1) == offer - delivered

    question = doc['questions']['time']
    del question['failures']
    question['outages'] = [{'failures': 'cut', 'start': 0.25, 'end': 0.75}]
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (published,) = projected_studies(model, n.attach(model, request, run(request)))
    (timed,) = published['runs']
    assert timed['loss'][0]['volume'] == (1 if offer - delivered == 2 else '1/2')
    assert timed['downtime'][0]['duration'] == '1/2'
    assert [
        (row['instant'], row['element'], row['change']) for row in timed['events']
    ] == [
        (
            '1/4',
            {'physical': 'p'},
            {
                'circuits': [
                    {'link': {'link': 'A-B'}, 'carrier': 'p', 'down': lost_circuits}
                ],
            },
        ),
        ('3/4', {'physical': 'p'}, {'circuits': []}),
    ]


def test_ambiguous_loop_share_refusal_uses_model_router_and_demand():
    doc = with_fault(
        model_document(
            ('S-U', 'S-M', 'U-M', 'U-E', 'M-D', 'E-T', 'D-T', 'M-T'),
            capacity=1000,
            horizon=10,
            fib=5,
            demands={'video': {'source': 'S', 'destination': 'T', 'rate': 160}},
        ),
        'M-T',
    )
    links = doc['network']['links']
    links['S-M']['metric'] = links['M-D']['metric'] = 2
    links['U-M']['capacity'] = 50
    doc['network']['nodes']['M']['fib_update_time'] = 0
    doc['domains']['net']['forwarding'].update(
        allocation='weighted',
        edge_weights='weights',
        weights={
            'weights': {
                'entries': [
                    {'router': 'M', 'link': link, 'value': weight}
                    for link, weight in [('M-T', 1), ('M-D', 1), ('U-M', 2), ('S-M', 1)]
                ]
            }
        },
    )
    with pytest.raises(n.Refused) as exc:
        run(n.ask(n.build_model(doc), 'time'))
    (issue,) = exc.value.refusals
    assert (issue.rule, issue.elements, issue.places[0].key_path) == (
        'not-implemented',
        ('M', 'video'),
        ('demands', 'video'),
    )
    assert 'loop shares' in issue.message


@requires_netgraph
def test_holder_does_not_add_capture_routers_or_change_fault_timing(tmp_path):
    doc = with_fault(model_document(horizon=2, fib=0), 'B-D')
    doc['network']['nodes'] = {'pop': {'nodes': doc['network']['nodes']}}
    for link in doc['network']['links'].values():
        link['ends'] = [f'pop/{node}' for node in link['ends']]
    doc['demands']['d'].update(source='pop/A', destination='pop/D')
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (study,) = n.attach(
        model, request, run(request, outputs=Outputs(tables_at=(0,)))
    ).studies
    assert (study.value('lost', 0), study.value('lost', 1)) == (0, 0)
    record = study.records[study.runs[0].tables_at[0]['table']]
    assert {row['node'] for row in record['forwarding']} == {
        f'pop/{node}' for node in 'ABCD'
    }
    path = tmp_path / 'model.yaml'
    path.write_text(n.write_model(model))
    table = tmp_path / 'table.json'
    table.write_text(
        json.dumps({'results': {'snapshot': record}}, default=_document_value)
    )
    assert replay(path, table)[0] == (10,)


def grouped(doc, link):
    """Hold the wire of *link* and its equal twin in one link record."""
    wire = doc['network']['links'][link]
    ends, capacity = wire['ends'], wire.pop('capacity')
    wire['links'] = {
        name: {'ends': ends, 'capacity': capacity} for name in ('w1', 'w2')
    }
    return doc


@pytest.mark.parametrize('effect', ['down', 'drop'])
def test_an_outage_of_a_link_group_names_its_wires(effect):
    doc = grouped(with_fault(model_document(horizon=2), 'A-B', effect), 'A-B')
    request = n.ask(n.build_model(doc), 'time')
    (study,) = n.attach(request.model, request, run(request)).studies
    start = next(event for event in study.runs[1].events if event.get('change'))
    assert start['element'] == {'link': 'A-B'}
    assert start['change'][effect] == targets(links=('A-B/w1', 'A-B/w2'))


def test_tied_peak_directions_of_one_expanded_link_use_sender_and_peer_order():
    doc = model_document(
        ('A-B', 'A-C'),
        capacity=10,
        demands={
            a + b: {'source': a, 'destination': b, 'rate': 2}
            for a, b in ('AB', 'BA', 'AC', 'CA')
        },
    )
    doc['network']['links'] = {'fan': {'ends': ['A', ['B', 'C']], 'capacity': 10}}
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    result = run(request)
    (study,) = n.attach(model, request, result).studies
    assert study.runs[0].peak == {
        'utilization': Fraction(1, 5),
        'start': 0,
        'directions': tuple(
            {'link': 'fan', 'from': a, 'to': b} for a, b in ('AB', 'AC', 'BA', 'CA')
        ),
    }


def test_simultaneous_events_use_typed_target_order_in_either_input_order():
    doc = model_document(
        ('A-B',),
        horizon=1,
        demands={
            'd': {'source': 'A', 'destination': 'B', 'rate': 10},
        },
    )
    doc['network']['links'] = {
        'wire': {'ends': ['A', 'B'], 'capacity': 10, 'count': 10}
    }
    doc['failures'] = {'left': {'links': 'wire[2]'}, 'right': {'links': 'wire[10]'}}
    for names in [('left', 'right'), ('right', 'left')]:
        doc['questions']['time']['outages'] = [
            {'failures': name, 'start': 0} for name in names
        ]
        model = n.build_model(doc)
        request = n.ask(model, 'time')
        (study,) = n.attach(model, request, run(request)).studies
        first, second = study.runs[0].events
        assert (first['position'], first['element']) == (1, {'link': 'wire[2]'})
        assert first['change'] == {'down': targets(links=('wire[2]', 'wire[10]'))}
        assert (second['position'], second['element'], second['batch']) == (
            2,
            {'link': 'wire[10]'},
            1,
        )
        assert 'change' not in second


def test_float_capture_offset_is_fraction_in_producer_and_fraction_text_in_document():
    request = n.ask(n.build_model(model_document()), 'time')
    (row,) = run(request, outputs=Outputs(tables_at=(0.06,))).studies[0].runs
    expected = Fraction(1080863910568919, 18014398509481984)
    (capture,) = row.tables_at
    assert type(capture['instant']) is Fraction
    assert type(row.run['requested_tables'][0]) is Fraction
    assert capture['instant'] == expected
    assert row.run['requested_tables'] == (expected,)
    recorded = row.record()
    assert recorded['run']['requested_tables'] == (str(expected),)
    assert recorded['tables_at'][0]['instant'] == str(expected)


@requires_netgraph
@pytest.mark.parametrize(
    'rate, scale, amounts',
    [
        (0.14, 100, (7, 7)),
        (0.1449999999999999, 100, (8, 7)),
        (0.145, 100, (8, 7)),
        (100, 0.145, (8, 7)),
    ],
)
def test_time_uses_the_bound_pair_offer_and_split(mocker, rate, scale, amounts):
    doc = model_document(
        ('A-B', 'A-C'),
        horizon=1,
        demands={
            'd': {
                'source': 'A',
                'destination': ['B', 'C'],
                'mode': 'pairwise',
                'rate': rate,
                'scale': scale,
            },
        },
    )
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    # NetLab-Model rounds the decimal offer up once: 14 stays 14, 14.4999... is
    # 15.
    declared = -(-Fraction(str(rate)) * Fraction(str(scale)) // 1)
    assert declared == sum(amounts)
    pairs = request.pairs
    spy = mocker.spy(type(pairs), 'units')
    result = run(request, outputs=Outputs(delivery=True, tables_at=(0,)))
    spy.assert_called_once_with(pairs, Fraction(1))
    (study,) = n.attach(model, request, result).studies
    (row,) = study.runs
    record = study.records[row.tables_at[0]['table']]
    assert tuple(item['delivered'] for item in row.delivery) == amounts
    assert (
        tuple(item['sources'][0]['units'] for item in record['offers']['rows'])
        == amounts
    )
    # Ask static replay to use its own bound offer, not the Sim record's offer.
    static_record = {key: value for key, value in record.items() if key != 'offers'}
    replay_req = n.ask(
        model,
        'replay',
        results=n.build_results({'results': {'snapshot': static_record}}),
    )
    (static,) = answer_replay(model, replay_req).studies
    assert tuple(static.leaf_value('delivered', 0)) == amounts


def test_drawn_link_process_is_executed_for_each_occurrence_but_not_for_control():
    doc = model_document(
        ('A-B',),
        horizon=16,
        fib=0,
        demands={
            'd': {'source': 'A', 'destination': 'B', 'rate': 5},
        },
    )
    doc['network']['links']['A-B'].update(
        time_to_failure={'mean': 5, 'distribution': 'constant'},
        time_to_repair={'mean': 2, 'distribution': 'constant'},
    )
    doc['questions']['time'].update(
        random_failures={'links': 'A-B'}, seed=91, iterations=2
    )
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    answer = n.attach(model, request, run(request))
    (study,) = answer.studies
    # Process faults start later, so each run's source case is healthy. The
    # undrawn control counts zero and each occurrence counts its own draw.
    (published,) = projected_studies(model, answer)
    assert [row['case'] for row in published['runs']] == [
        source_case(count=0),
        source_case(count=1),
        source_case(count=1),
    ]
    control, *draws = study.runs
    assert control.context['control'] is True
    assert study.value('lost', 0, control=True) == 0
    assert study.value('downtime', 0, control=True) == (0,)
    assert control.events == ()
    assert [row.context['occurrence'] for row in draws] == [0, 1]
    for i, row in enumerate(draws):
        assert study.value('lost', 0, occurrence=i) == 5 * (2 + 2)
        assert study.value('downtime', 0, occurrence=i) == (4,)
        assert [
            (event['instant'], event['kind'], event['element'], event['cause'])
            for event in row.events
        ] == [
            (instant, kind, {'link': 'A-B'}, {'kind': 'process'})
            for instant, kind in (
                (5, 'failed'),
                (7, 'repaired'),
                (12, 'failed'),
                (14, 'repaired'),
            )
        ]


def test_drawn_faults_follow_the_document_seed():
    # The seed of the study is written in the document, and NetLab-Model draws
    # the faults of each occurrence from it. The run takes no seed of its own.
    doc = model_document(
        ('A-B',),
        horizon=50,
        fib=0,
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': 5}},
    )
    doc['network']['links']['A-B'].update(
        time_to_failure={'mean': 5}, time_to_repair={'mean': 2}
    )
    doc['questions']['time'].update(
        random_failures={'links': 'A-B'}, seed=91, iterations=1
    )

    def failures(model):
        request = n.ask(model, 'time')
        (study,) = n.attach(model, request, run(request)).studies
        (timed,) = (r for r in request.studies[0].time_runs if not r.control)
        drawn = [
            fault.start
            for fault in timed.process_faults(model, request.time)
            if fault.start < 50
        ]
        seen = [e['instant'] for e in study.runs[1].events if e['kind'] == 'failed']
        assert seen == drawn
        return seen

    model = n.build_model(doc)
    first = failures(model)
    assert first and first == failures(n.build_model(doc))
    assert failures(model.with_seed('time', 92)) != first
    with pytest.raises(TypeError, match='seed'):
        run(n.ask(model, 'time'), seed=92)


def test_nonsettling_capacity_sharing_refuses_with_model_claims_and_links():
    def request(ab):
        doc = model_document(
            ('A-B', 'B-C', 'C-D', 'D-A'),
            horizon=1,
            demands={
                'a': {'source': 'A', 'destination': 'D', 'rate': 1},
                'b': {'source': 'C', 'destination': 'B', 'rate': 2},
            },
        )
        for (link, wire), capacity in zip(
            doc['network']['links'].items(),
            (ab, 20, 2, 20),
            strict=True,
        ):
            sender, receiver = wire['ends']
            doc['network']['links'][link]['capacity'] = {sender: capacity, receiver: 0}
        return n.ask(n.build_model(doc), 'time')

    control = request(20)
    (study,) = n.attach(
        control.model, control, run(control, outputs=Outputs(delivery=True))
    ).studies
    assert tuple(row['delivered'] for row in study.runs[0].delivery) == (1, 1)
    assert study.value('lost', 0) == 1

    with pytest.raises(n.Refused) as exc:
        run(request(1))
    (issue,) = exc.value.refusals
    assert issue.rule == 'not-implemented'
    assert issue.message == (
        'Capacity sharing did not settle before time zero at priority 0 for demands a, b '
        'on links A-B (A, B) from A, C-D (C, D) from C. What each of them loses depends '
        'on the others, and the rounds of the loss rule alternate between states. Try '
        'another `resolution`'
    )
    assert issue.elements == ('a', 'b', 'A-B (A, B)', 'C-D (C, D)')
    assert tuple(place.key_path for place in issue.places) == (
        ('network', 'links', 'A-B', 'capacity'),
        ('network', 'links', 'C-D', 'capacity'),
        ('demands', 'a'),
        ('demands', 'b'),
    )


@pytest.mark.parametrize('group', ['a_failures', 'z_failures'])
def test_unsupported_routing_domains_are_located_not_failure_groups(group):
    doc = model_document()
    forwarding = {'routing': 'shortest_paths', 'admission': 'none'}
    doc['domains'] = {
        'left': {'nodes': 'A', 'forwarding': forwarding},
        'right': {'nodes': 'D', 'forwarding': forwarding},
        group: {'nodes': 'B', 'failure': {}},
    }
    request = n.ask(n.build_model(doc), 'time')
    with pytest.raises(n.Refused) as exc:
        run(request)
    (issue,) = exc.value.refusals
    assert (issue.rule, issue.message, issue.elements) == (
        'not-implemented',
        'NetLab-Sim supports one routing domain. Found left, right',
        ('left', 'right'),
    )
    assert tuple(place.key_path for place in issue.places) == (
        ('domains', 'left'),
        ('domains', 'right'),
    )


@pytest.mark.parametrize(
    'options,status,covered',
    [
        ({'baseline_iterations': 1}, 'incomplete_baseline', (0, 0)),
        ({'event_budget': 3}, 'budget_exceeded', (0, 0)),
    ],
)
def test_time_stops_attach_without_inventing_coverage(options, status, covered):
    doc = with_fault(model_document(time='ms', horizon=100, fib=50), 'B-D')
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    outputs = Outputs(delivery=True, tables_at=(0, 60))
    answer = n.attach(model, request, run(request, outputs=outputs, **options))
    (study,) = answer.studies
    cut = study.runs[1]
    assert (cut.run['status'], cut.covered, cut.run['horizon']) == (
        status,
        covered,
        100,
    )
    assert study.value('stable_from', 1) is None
    assert cut.loss == cut.downtime == cut.delivery == cut.events == ()
    assert cut.peak is None
    assert study.value('lost', 1) is None
    assert cut.tables_at == tuple(
        {'instant': t, 'reason': cut.run.get('reason', status)} for t in (0, 60)
    )
    assert cut.convergence == {'reason': cut.run.get('reason', status)}
    control = n.attach(model, request, run(request, outputs=outputs)).studies[0]
    assert control.value('stable_from', 1) == 50
    (published,) = projected_studies(model, answer)
    exported = published['runs'][1]
    assert exported['run']['status'] == status and exported['run']['covered'] == list(
        covered
    )
    assert exported['loss'] == exported['downtime'] == exported['delivery'] == []
    assert 'peak' not in exported
    assert exported['tables_at'] == [
        {
            'instant': t,
            'status': 'not_captured',
            'reason': cut.run.get('reason', status),
        }
        for t in (0, 60)
    ]
    assert published['records'].keys() == {
        entry['table']
        for entry in published['runs'][0]['tables_at']
        if 'table' in entry
    }


@pytest.mark.parametrize(
    'quiet,status',
    [(None, 'converged'), (50, 'converged'), (51, 'deadline_exceeded')],
)
def test_the_question_quiet_time_decides_convergence(quiet, status):
    # The cut's last FIB update is at 50 ms and coverage ends at 100 ms, so
    # the final stretch without events lasts 50 ms: it meets the default 0
    # and 50, not 51. The document decides; a run option cannot.
    doc = with_fault(model_document(time='ms', horizon=100, fib=50), 'B-D')
    if quiet is not None:
        doc['questions']['time']['quiet_time'] = quiet
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    assert request.time.quiet_time == (quiet or 0)
    with pytest.raises(TypeError, match='quiet'):
        run(request, quiet=60)
    answer = n.attach(model, request, run(request))
    (study,) = answer.studies
    cut = study.runs[1]
    assert (cut.run['status'], cut.run['quiet_time']) == (status, quiet or 0)
    assert dict(cut.convergence) == (
        {'stable_from': 50, 'last_fib_update': 50}
        if status == 'converged'
        else {'last_fib_update': 50, 'reason': 'deadline_exceeded'}
    )
    assert study.value('stable_from', 1) == (50 if status == 'converged' else None)
    assert study.runs[0].run['status'] == 'converged'


def outage_line(effect, start, end, quiet, *, time='s', horizon=10):
    """A sends 4 to C over `wire`; the outage takes it down or drops on it.

    With effect `backup`, it drops on a costlier parallel link that carries
    nothing, so neither forwarding nor delivery changes.
    """
    links = {'wire': {'ends': ['A', 'C'], 'capacity': 10, 'metric': 1}}
    cut = 'wire'
    if effect == 'backup':
        links['backup'] = {**links['wire'], 'metric': 2}
        cut = 'backup'
    question = {
        'type': 'loss_over_time',
        'demands': 'use',
        'horizon': horizon,
        'outages': [{'failures': 'cut', 'start': start, 'end': end}],
    }
    if quiet is not None:
        question['quiet_time'] = quiet
    return {
        'units': {'time': time, 'resolution': 1},
        'network': {
            'nodes': {
                node: {'detection_time': 0, 'fib_update_time': 0} for node in 'AC'
            },
            'links': links,
        },
        'domains': {
            'ip': {
                'nodes': '**',
                'spf_delay': 0,
                'forwarding': {'routing': 'shortest_paths', 'admission': 'none'},
            }
        },
        'demands': {'use': {'source': 'A', 'destination': 'C', 'rate': 4}},
        'failures': {
            'cut': {'links': cut, 'effect': 'drop' if effect == 'backup' else effect}
        },
        'questions': {'q': question},
    }


def quiet_outcome(doc, **outputs):
    model = n.build_model(doc)
    request = n.ask(model, 'q')
    (study,) = n.attach(model, request, run(request, **outputs)).studies
    (result,) = study.runs
    return result


@pytest.mark.parametrize('time', ['s', 'ms'])
@pytest.mark.parametrize('quiet,start', [(3, None), (2, 8)])
def test_an_event_that_keeps_forwarding_still_restarts_the_quiet_interval(
    quiet, start, time
):
    # The backup link drops over [6, 8) while traffic stays on the wire: no
    # forwarding or delivery changes, but both outage events change the
    # network's state. The last one at 8 leaves 2 of the horizon 10, short of
    # 3. A table capture at 9 and the end of coverage are no events.
    result = quiet_outcome(
        outage_line('backup', 6, 8, quiet, time=time),
        outputs=Outputs(tables_at=(0, 9)),
    )
    assert [(e['instant'], e['kind']) for e in result.events] == [
        (6, 'outage_start'),
        (8, 'outage_end'),
    ]
    assert result.loss[0]['volume'] == 0
    assert result.run['quiet_time'] == quiet
    assert dict(result.convergence) == (
        {'reason': 'deadline_exceeded'} if start is None else {'stable_from': start}
    )
    assert result.run['status'] == (
        'deadline_exceeded' if start is None else 'converged'
    )


@pytest.mark.parametrize('time', ['s', 'ms'])
@pytest.mark.parametrize('effect', ['down', 'drop'])
def test_the_quiet_interval_starts_at_the_last_event_on_a_working_line(effect, time):
    # Each outage of the carrying wire changes delivery at both ends, so the
    # quiet interval starts at its end; it settles once it lasts quiet_time.
    cases = [
        (6, 8, 3, 10, None),
        (5, 8, 3, 10, None),
        (5, 7, 3, 10, 7),
        (4, 7, 3, 10, 7),
        (6, 8, 2, 10, 8),
        (6, 8, None, 10, 8),
        (6, 8, 0, 10, 8),
        (3, 6, 3, 10, 6),
        (6, 10, 3, 10, 6),
        (0.6, 0.7, 0.3, 1, 0.7),
        (0.6, 0.7, 0.3001, 1, None),
    ]
    observed, expected = [], []
    for start, end, quiet, horizon, converged in cases:
        result = quiet_outcome(
            outage_line(effect, start, end, quiet, time=time, horizon=horizon)
        )
        events = [e['instant'] for e in result.events]
        observed.append(
            (events, result.loss[0]['volume'], result.convergence.get('stable_from'))
        )
        a, b = Fraction(str(start)), Fraction(str(end))
        expected.append(
            (
                [a, b] if end < horizon else [a],
                4 * (b - a),
                None if converged is None else Fraction(str(converged)),
            )
        )
    assert observed == expected


@pytest.mark.parametrize('budget,end,loss', [(0, 20, 0), (8, 70, 250)])
def test_budget_stop_preserves_prefix_and_excludes_the_unprocessed_instant(
    budget,
    end,
    loss,
):
    doc = with_fault(model_document(time='ms', horizon=100, fib=50), 'B-D')
    doc['questions']['time'].pop('failures')
    doc['questions']['time']['outages'] = [{'failures': 'cut', 'start': 20}]
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    result = run(request, event_budget=budget, outputs=Outputs(tables_at=(10, end)))
    answer = n.attach(model, request, result)
    (study,) = answer.studies
    (row,) = study.runs
    assert (row.run['status'], row.covered, row.run['horizon']) == (
        'budget_exceeded',
        (0, end),
        100,
    )
    available, stopped = row.tables_at
    assert available['instant'] == 10 and available['table'] in study.records
    assert stopped == {'instant': end, 'reason': 'budget_exceeded'}
    assert row.convergence == {'reason': 'budget_exceeded'}
    assert [(event['instant'], event['kind']) for event in row.events] == (
        [(20, 'outage_start')] if loss else []
    )
    assert study.value('lost', 0) == loss
    assert study.value('downtime', 0) == (50 if loss else 0,)
    assert study.value('peak', 0) == Fraction(5, 11)
    assert n.attach(model, request, run(request)).studies[0].value('lost', 0) == 250
    (published,) = projected_studies(model, answer)
    (exported,) = published['runs']
    assert exported['run']['status'] == 'budget_exceeded'
    assert exported['run']['covered'] == [0, end]
    assert exported['loss'][0]['volume'] == loss
    assert exported['tables_at'] == [
        {'instant': 10, 'status': 'recorded', 'table': available['table']},
        {'instant': end, 'status': 'not_captured', 'reason': 'budget_exceeded'},
    ]


def maintenance_document():
    doc = model_document(
        ('A-B', 'B-D', 'A-C', 'C-D', 'A-E', 'E-D'),
        demands={'gold': {'source': 'A', 'destination': 'D', 'rate': 8}},
        capacity=10,
        horizon=200,
        fib=0,
    )
    for rank, node in enumerate('BCE', 1):
        doc['network']['nodes'][node]['attrs'] = {'rank': rank}
    doc['domains']['net']['drain'] = {'hard': 'exclude'}
    doc['failures'] = {
        'any-link': {'links': '**', 'any': 1},
        'cd': {'links': 'C-D'},
        'ae': {'links': 'A-E'},
    }
    doc['maintenance'] = {
        'upgrade': {
            'select': {'nodes': ['B', 'C', 'E']},
            'phases': [{'drain': 'hard'}],
            'duration': 60,
            'order': ['attrs.rank'],
            'gate': ['operating'],
        }
    }
    doc['questions']['operating'] = {
        'questions': {
            'one-more': {
                'type': 'placement',
                'demands': 'gold',
                'failures': ['any-link'],
                'max_loss': [{'demands': 'gold', 'limit': 0}],
            }
        }
    }
    doc['questions']['time']['maintenance'] = ['upgrade']
    return doc


def gold_violations(call, surviving, extra_links=()):
    if len(surviving) >= 2:
        return ()
    # Case zero is the zero-weight healthy control. The one-link cuts follow
    # address order. If only one path survives, either of its links loses all gold.
    wires = ('A-B', 'A-C', 'A-E', 'B-D', 'C-D', 'E-D', *extra_links)
    hits = [
        i
        for i, wire in enumerate(wires, 1)
        if not surviving or surviving[0] in wire.split('-')
    ]
    return (
        {
            'question': 'operating/one-more',
            'at': call.time,
            'violations': tuple(
                {
                    'state': call.states[0][1].drains.tasks,
                    'study': 'any-link',
                    'case': case,
                    'bound': 'max_loss',
                    'key': 0,
                    'value': 8,
                    'limit': 0,
                }
                for case in hits
            ),
        },
    )


@pytest.mark.parametrize('outages,lost', [(False, 0), (True, 80)])
def test_bound_plan_gate_sees_candidate_and_effective_state(outages, lost, tmp_path):
    doc = maintenance_document()
    if outages:
        doc['questions']['time']['outages'] = [
            {'failures': 'cd', 'start': 30, 'end': 90},
            {'failures': 'ae', 'start': 40, 'end': 50},
        ]
    model = n.build_model(doc)
    if not outages:
        path = tmp_path / 'maintenance.yaml'
        path.write_text(n.write_model(model))
        model = n.read_model(path)
    request = n.ask(model, 'time')
    calls = []

    def node_names(rows):
        return tuple(model.nodes.addresses[index] for index in rows)

    def gate(call):
        assert call.questions == ('operating/one-more',)
        cut = tuple(model.links.addresses[index] for index in call.case.failures.links)
        current = node_names(call.case.drains.exclude.nodes)
        admitted = tuple(task.identity[-1] for task in call.admitted)
        candidate = None if call.candidate is None else call.candidate.identity[-1]
        effect = () if candidate is None else (candidate,)
        masked = node_names(call.states[0][1].drains.exclude.nodes)
        assert set(masked) == set(current) | set(effect)
        calls.append((call.time, cut, current, admitted, candidate))
        surviving = tuple(
            node
            for node in 'BCE'
            if node not in masked and not {f'A-{node}', f'{node}-D'}.intersection(cut)
        )
        return gold_violations(call, surviving)

    (study,) = n.attach(model, request, run(request, gate=gate)).studies
    (row,) = study.runs
    assert calls[:3] == [
        (0, (), (), (), 'B'),
        (0, (), ('B',), ('B',), 'C'),
        (0, (), ('B',), ('B',), 'E'),
    ]
    assert [entry for entry in calls if entry[0] == 60][:2] == [
        (60, ('C-D',) if outages else (), (), (), 'C'),
        (60, ('C-D',) if outages else (), ('C',), ('C',), 'E'),
    ]
    assert (120, (), (), (), 'E') in calls
    if outages:
        assert (30, ('C-D',), ('B',), (), None) in calls
        assert not any(entry[0] == 30 and entry[-1] is not None for entry in calls)
    task_events = [
        (e['instant'], e['kind'], e['element']['task'][-1])
        for e in row.events
        if e['kind'] in {'task_start', 'task_end'}
    ]
    assert task_events == [
        (0, 'task_start', 'B'),
        (60, 'task_end', 'B'),
        (60, 'task_start', 'C'),
        (120, 'task_end', 'C'),
        (120, 'task_start', 'E'),
        (180, 'task_end', 'E'),
    ]
    first_wait = next(e for e in row.events if e['kind'] == 'task_wait')
    assert first_wait['instant'] == 0 and first_wait['element']['task'][-1] == 'C'
    assert first_wait['reason'] == {
        'kind': 'gate',
        'checks': (
            {
                'question': 'operating/one-more',
                'at': 0,
                'violations': tuple(
                    {
                        'state': (('upgrade', 'nodes', 'B'), ('upgrade', 'nodes', 'C')),
                        'study': 'any-link',
                        'case': case,
                        'bound': 'max_loss',
                        'key': 0,
                        'value': 8,
                        'limit': 0,
                    }
                    for case in (3, 6)
                ),
            },
        ),
    }
    assert study.value('lost', 0) == lost
    assert study.value('downtime', 0) == (10 if outages else 0,)


def test_gate_wait_keeps_evidence_from_each_callback_return():
    model = n.build_model(maintenance_document())
    request = n.ask(model, 'time')
    shared = {'question': 'operating/one-more', 'violations': [{}, {}]}
    expected = [(0, 'C', (3, 6)), (0, 'E', (2, 5)), (60, 'E', (1, 4))]

    def run_with(reuse):
        returned = []

        def gate(call):
            drained = {task[-1] for task in call.states[0][1].drains.tasks}
            result = gold_violations(call, tuple(sorted(set('BCE') - drained)))
            if not result:
                return ()
            (entry,) = result
            returned.append(
                (
                    call.time,
                    call.candidate.identity[-1],
                    tuple(v['case'] for v in entry['violations']),
                )
            )
            if reuse:
                for cached, current in zip(
                    shared['violations'], entry['violations'], strict=True
                ):
                    cached.update(current)
                shared['at'] = entry['at']
                return (shared,)
            return result

        (study,) = projected_studies(
            model, n.attach(model, request, run(request, gate=gate))
        )
        (row,) = study['runs']
        waits = [
            (
                e['instant'],
                e['element']['task'][-1],
                tuple(v['case'] for v in e['reason']['checks'][0]['violations']),
            )
            for e in row['events']
            if e['kind'] == 'task_wait'
        ]
        assert returned == expected
        return waits

    assert run_with(False) == run_with(True) == expected


def test_overlapping_gate_groups_ask_each_question_once_per_candidate():
    doc = maintenance_document()
    questions = doc['questions']['operating']['questions']
    questions['inner'] = {'questions': {'load': dict(questions['one-more'])}}
    west = doc['maintenance']['upgrade']
    west['select'] = {'nodes': 'B'}
    doc['maintenance']['east'] = {
        **west,
        'select': {'nodes': 'C'},
        'gate': ['operating/inner'],
    }
    doc['questions']['time']['maintenance'].append('east')
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    calls = []

    def gate(call):
        calls.append((call.time, call.candidate.identity[-1], call.questions))
        return ()

    (study,) = n.attach(model, request, run(request, gate=gate)).studies
    names = ('operating/inner/load', 'operating/one-more')
    assert calls == [(0, 'B', names), (0, 'C', names)]
    assert [
        row['element']['task'][-1]
        for row in study.runs[0].events
        if row['kind'] == 'task_start'
    ] == ['B', 'C']


def test_gated_plan_without_callback_refuses_and_refused_gate_keeps_coverage():
    doc = maintenance_document()
    doc['maintenance']['upgrade']['windows'] = [{'start': 10, 'end': 200}]
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    with pytest.raises(n.Refused) as refused:
        run(request)
    (issue,) = refused.value.refusals
    assert 'netlab run' in issue.message
    assert issue.places[0].key_path == ('maintenance', 'upgrade', 'gate')
    result = run(
        request,
        gate=lambda _: (
            {
                'kind': 'gate_refused',
                'at': 10,
                'question': 'operating/one-more',
                'message': 'unproved',
                'q': 1,
                'cases': ({'state': (), 'study': 'any-link', 'case': 1},),
            },
        ),
        outputs=Outputs(tables_at=(9, 10)),
    )
    answer = n.attach(model, request, result)
    (study,) = answer.studies
    (row,) = study.runs
    assert (row.run['status'], row.covered, row.run['horizon']) == (
        'gate_refused',
        (0, 10),
        200,
    )
    assert row.run['reason'] == {
        'kind': 'gate',
        'checks': (
            {
                'kind': 'gate_refused',
                'at': 10,
                'question': 'operating/one-more',
                'message': 'unproved',
                'q': 1,
                'cases': ({'state': (), 'study': 'any-link', 'case': 1},),
            },
        ),
    }
    assert row.tables_at[-1] == {'instant': 10, 'reason': row.run['reason']}
    assert study.value('lost', 0) == 0
    assert not any(event['kind'] == 'task_start' for event in row.events)
    assert study.value('stable_from', 0) is None
    (published,) = projected_studies(model, answer)
    (exported,) = published['runs']
    reason = {
        'kind': 'gate',
        'checks': [
            {
                'kind': 'gate_refused',
                'at': 10,
                'question': 'operating/one-more',
                'message': 'unproved',
                'q': 1,
                'cases': [{'state': [], 'study': 'any-link', 'case': 1}],
            }
        ],
    }
    assert exported['run']['reason'] == exported['convergence']['reason'] == reason
    assert exported['tables_at'][-1] == {
        'instant': 10,
        'status': 'not_captured',
        'reason': reason,
    }


def test_standalone_command_refuses_gate_and_selects_only_time_questions(tmp_path):
    doc = maintenance_document()
    doc['questions']['plain'] = {
        'type': 'loss_over_time',
        'horizon': 10,
        'demands': 'gold',
    }
    path = tmp_path / 'model.yaml'
    path.write_text(n.write_model(n.build_model(doc)))

    def invoke(*args):
        return subprocess.run(
            [sys.executable, '-m', 'netlab_sim', 'run', str(path), *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    output = tmp_path / 'answer.json'
    output.write_bytes(b'old answer')
    refused = invoke('--question', 'plain', '--question', 'time', '-r', str(output))
    assert (refused.returncode, refused.stdout) == (1, '')
    gate_line, gate_column = next(
        (i, line.index('- operating') + 1)
        for i, line in enumerate(path.read_text().splitlines(), 1)
        if '- operating' in line
    )
    assert 'netlab run' in refused.stderr
    assert f'{path}:{gate_line}:{gate_column}' in refused.stderr
    mixed = invoke('--question', 'plain', '--question', 'operating/one-more', '-r', '-')
    assert (mixed.returncode, mixed.stdout) == (1, '')
    assert 'operating/one-more' in mixed.stderr and 'netlab run' in mixed.stderr
    accepted = invoke('--question', 'plain', '--no-results')
    assert (accepted.returncode, accepted.stdout, accepted.stderr) == (0, '', '')
    assert output.read_bytes() == b'old answer'
    assert set(tmp_path.iterdir()) == {path, output}


@pytest.mark.parametrize('alone', [False, True])
def test_model_plan_batch_or_individual_tasks(alone):
    doc = maintenance_document()
    plan = doc['maintenance']['upgrade']
    if alone:
        # The map form reads none of the plan's admission policy.
        plan['windows'] = [{'start': 100, 'end': 101}]
        doc['questions']['time']['maintenance'] = {'upgrade': {'any': 1}}
    else:
        plan.pop('gate')
        plan.pop('order')
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    studies = n.attach(model, request, run(request)).studies
    if alone:
        assert len(studies) == 3
        for node, study in zip('BCE', studies, strict=True):
            (row,) = study.runs
            assert row.context['task'] == ('upgrade', 'nodes', node)
            assert [(e['instant'], e['kind'], e['element']) for e in row.events] == [
                (0, 'task_start', {'task': ('upgrade', 'nodes', node)}),
                (60, 'task_end', {'task': ('upgrade', 'nodes', node)}),
            ]
            assert study.value('lost', 0) == 0
    else:
        (study,) = studies
        (row,) = study.runs
        start = row.events[:3]
        assert [e['element']['task'][-1] for e in start] == ['B', 'C', 'E']
        assert start[0]['change']['drained']['hard']['nodes'] == ('B', 'C', 'E')
        assert [e['batch'] for e in start[1:]] == [1, 1]
        assert all(e['instant'] == 0 for e in start)
        assert study.value('lost', 0) == 480
        assert study.value('downtime', 0) == (60,)


def test_model_plan_limits_and_window_record_wait_and_terminal_work():
    doc = maintenance_document()
    plan = doc['maintenance']['upgrade']
    plan.pop('gate')
    for node in 'BCE':
        doc['network']['nodes'][node]['attrs']['site'] = (
            'west' if node != 'E' else 'east'
        )
    doc['domains']['west'] = {'nodes': ['B', 'C'], 'max_unavailable': {'nodes': 1}}
    plan['windows'] = [{'start': 10, 'end': 150}]
    doc['questions']['time']['horizon'] = 90
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (study,) = n.attach(model, request, run(request)).studies
    (row,) = study.runs
    wait = next(
        e for e in row.events if e['instant'] == 10 and e['kind'] == 'task_wait'
    )
    assert wait['reason'] == dict(
        kind='limits', of='nodes', domain='west', limit=1, usage=1
    )
    assert [
        (e['instant'], e['kind'], e['element']['task'][-1]) for e in row.events
    ] == [
        (0, 'task_wait', 'B'),
        (0, 'task_wait', 'C'),
        (0, 'task_wait', 'E'),
        (10, 'task_start', 'B'),
        (10, 'task_wait', 'C'),
        (10, 'task_start', 'E'),
        (70, 'task_end', 'B'),
        (70, 'task_end', 'E'),
        (70, 'task_start', 'C'),
        (90, 'task_still_running', 'C'),
    ]
    assert study.value('lost', 0) == 0


@pytest.mark.parametrize('alternate,delivered', [(5, 4), (7, 8), (10, 8)])
def test_effective_metric_is_not_added_to_the_original_cost(alternate, delivered):
    doc = model_document(
        ('0-1',),
        horizon=80,
        fib=0,
        demands={'gold': {'source': '0', 'destination': '1', 'rate': 8}},
    )
    doc['network']['links'] = {
        'fast': {'ends': ['0', '1'], 'capacity': 10, 'metric': 3},
        'slow': {'ends': ['0', '1'], 'capacity': 4, 'metric': alternate},
    }
    doc['domains']['net']['drain'] = {'soft': {'metric': 3}}
    doc['maintenance'] = {
        'work': {
            'select': {'links': 'fast'},
            'phases': [{'drain': 'soft'}],
            'duration': 60,
        }
    }
    doc['questions']['time']['maintenance'] = ['work']
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (study,) = n.attach(
        model, request, run(request, outputs=Outputs(delivery=True))
    ).studies
    (row,) = study.runs
    expected = (
        [((0, 80), 8)] if delivered == 8 else [((0, 60), delivered), ((60, 80), 8)]
    )
    assert [(item['interval'], item['delivered']) for item in row.delivery] == expected
    assert study.value('lost', 0) == (8 - delivered) * 60
    assert row.peak['directions'] == (
        {'link': 'slow' if alternate == 5 else 'fast', 'from': '0'},
    )


@pytest.mark.parametrize('policy', [{'metric': 100}, 'last_resort'])
def test_node_drain_uses_bound_named_endpoints(policy):
    doc = maintenance_document()
    plan = doc['maintenance']['upgrade']
    del plan['gate']
    plan.update(select={'nodes': 'B'}, phases=[{'drain': 'soft'}])
    doc['domains']['net']['drain']['soft'] = policy
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    answer = n.attach(model, request, run(request))
    (study,) = answer.studies
    (row,) = study.runs
    assert [event['change'] for event in row.events] == [
        {'drained': {'soft': targets(nodes=('B',)), 'hard': targets()}},
        {'drained': {'soft': targets(), 'hard': targets()}},
    ]
    assert study.value('lost', 0) == 0
    (published,) = projected_studies(model, answer)
    (timed,) = published['runs']
    empty = {'nodes': [], 'links': [], 'edges': []}
    assert [e['change'] for e in timed['events']] == [
        {'drained': {'soft': {**empty, 'nodes': ['B']}, 'hard': empty}},
        {'drained': {'soft': empty, 'hard': empty}},
    ]


@pytest.mark.parametrize('directional', [False, True])
def test_drain_distinguishes_whole_expanded_wires_and_their_directions(directional):
    doc = model_document(
        ('A-B', 'A-C'),
        horizon=80,
        fib=0,
        demands={'d': {'source': 'B', 'destination': 'A', 'rate': 5}},
    )
    doc['network']['links'] = {'fan': {'ends': ['A', ['B', 'C']], 'capacity': 11}}
    doc['domains']['net']['drain'] = {'soft': 'last_resort'}
    doc['maintenance'] = {
        'work': {
            'select': {'links': 'fan', **({'from': 'A'} if directional else {})},
            'phases': [{'drain': 'soft'}],
            'duration': 60,
        }
    }
    doc['questions']['time']['maintenance'] = ['work']
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    answer = n.attach(model, request, run(request, outputs=Outputs(tables_at=(10,))))
    (study,) = answer.studies
    (row,) = study.runs
    soft = targets()
    if directional:
        refs = [{'link': 'fan', 'from': 'A', 'to': node} for node in 'BC']
        record_refs = tuple({'links': 'fan', 'from': 'A', 'to': node} for node in 'BC')
        soft['edges'] = tuple(refs)
    else:
        refs = [{'link': 'fan', 'ends': ['A', node]} for node in 'BC']
        record_refs = tuple(
            {'links': 'fan', 'from': a, 'to': b} for a, b in ('AB', 'AC', 'BA', 'CA')
        )
        soft['links'] = tuple({'link': 'fan', 'ends': ('A', node)} for node in 'BC')
    assert row.events[0]['change'] == {
        'drained': {'hard': targets(), 'soft': soft},
    }
    assert study.records[row.tables_at[0]['table']]['case'] == {
        'drain': {'soft': record_refs}
    }
    assert study.value('lost', 0) == 0
    (published,) = projected_studies(model, answer)
    (timed,) = published['runs']
    assert [
        (e['position'], e['element'], e.get('batch')) for e in timed['events'][:2]
    ] == [
        (1, {'task': ['work', 'links', refs[0]]}, None),
        (2, {'task': ['work', 'links', refs[1]]}, 1),
    ]
    empty = {'nodes': [], 'links': [], 'edges': []}
    field = 'edges' if directional else 'links'
    assert [e['change'] for e in timed['events'] if 'change' in e] == [
        {'drained': {'hard': empty, 'soft': {**empty, field: refs}}},
        {'drained': {'hard': empty, 'soft': empty}},
    ]


@pytest.mark.parametrize('mode', ['soft', 'hard'])
def test_drain_capture_keeps_the_routed_condition_or_refuses_only_the_offset(mode):
    doc = maintenance_document()
    plan = doc['maintenance']['upgrade']
    plan.pop('gate')
    plan.update(select={'links': 'B-D'}, phases=[{'drain': mode}])
    doc['domains']['net']['drain']['soft'] = 'last_resort'
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    outputs = Outputs(tables_at=(0, 10, 60, 65))
    (study,) = n.attach(model, request, run(request, outputs=outputs)).studies
    (row,) = study.runs
    assert [cap['instant'] for cap in row.tables_at] == [0, 10, 60, 65]
    if mode == 'soft':
        during = {'drain': {'soft': ({'links': 'B-D'},)}}
        assert [study.records[cap['table']].get('case') for cap in row.tables_at] == [
            during,
            during,
            None,
            None,
        ]
    else:
        assert row.tables_at[:2] == tuple(
            {'instant': t, 'reason': 'unsupported_capture_action'} for t in (0, 10)
        )
        assert all(cap['table'] in study.records for cap in row.tables_at[2:])
    assert study.value('lost', 0) == 0


@pytest.mark.parametrize('form', ['measured', 'before_measurement'])
def test_mixed_gate_stop_keeps_violation_and_refusal(form):
    import numpy as np

    doc = maintenance_document()
    plan = doc['maintenance']['upgrade']
    plan.update(select={'nodes': 'B'}, windows=[{'start': 10, 'end': 200}])
    questions = doc['questions']['operating']['questions']
    questions['refused'] = {
        'type': 'placement',
        'demands': 'gold',
        'max_loss': [{'demands': 'gold', 'limit': 0}],
    }
    if form == 'before_measurement':
        questions['refused']['forwarding'] = {'table': 'missing'}
    # The loss bound sees both C and E cut in addition to the candidate drain.
    questions['one-more']['failures'] = ['both']
    doc['failures']['both'] = {'links': ['C-D', 'E-D'], 'any': 'all'}
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (task,) = request.time.maintenance[0].tasks
    # The state the gate is asked on at 10: B drained, nothing failed.
    base = n.TimeCaseResolver(model).resolve((), tasks=((task, 0),))
    if form == 'before_measurement':
        with pytest.raises(n.Refused) as refused:
            n.ask(model, 'operating/refused', base=base)
    else:
        static = n.ask(model, 'operating/refused', base=base)
        # An engine that finds no placement reports a failed case with zero counts.
        zero = np.zeros((1, 1), dtype=np.int64)
        failed = n.ResultStudy(
            None,
            ('failed',),
            zero,
            zero,
            zero,
            zero,
            zero,
            None,
            None,
            (8,),
            (8,),
            (0,),
            (None,),
            leaves=static.leaves,
            leaf_amounts=dict(
                offered=zero,
                delivered=zero,
                lost_path=zero,
                lost_capacity=zero,
                excused=zero,
            ),
            state=0,
            case_outputs=n.CaseOutputs(
                1, failures={0: n.ForwardingFailure('reaction', 'no placement')}
            ),
        )
        with pytest.raises(n.BoundRefused) as refused:
            n.attach(
                model,
                static,
                n.Result(static.token, static.network.units.resolution, (failed,)),
            )
    diagnostic = dict(n.gate_refusal_reason('operating/refused', refused.value), at=10)

    def gate(call):
        assert call.time == 10 and call.questions == (
            'operating/one-more',
            'operating/refused',
        )
        assert call.states[0][1] == base
        return (
            {
                'question': 'operating/one-more',
                'at': 10,
                'violations': (
                    {
                        'state': (('upgrade', 'nodes', 'B'),),
                        'study': 'both',
                        'case': 1,
                        'bound': 'max_loss',
                        'value': 8,
                        'limit': 0,
                        'key': 0,
                    },
                ),
            },
            diagnostic,
        )

    answer = n.attach(
        model, request, run(request, gate=gate, outputs=Outputs(tables_at=(9, 10)))
    )
    (published,) = projected_studies(model, answer)
    (row,) = published['runs']
    assert (row['run']['status'], row['run']['covered']) == ('gate_refused', [0, 10])
    assert [entry['volume'] for entry in row['loss']] == [0]
    assert [e['kind'] for e in row['events']] == [
        'task_wait',
        'task_never_started',
    ]  # wait for the window at zero
    reason = row['run']['reason']
    assert row['convergence']['reason'] == reason
    assert row['tables_at'][-1] == {
        'instant': 10,
        'status': 'not_captured',
        'reason': reason,
    }
    assert reason['kind'] == 'gate'
    violation, refused_entry = reason['checks']
    assert violation == {
        'question': 'operating/one-more',
        'at': 10,
        'violations': [
            {
                'state': [['upgrade', 'nodes', 'B']],
                'study': 'both',
                'case': 1,
                'bound': 'max_loss',
                'value': 8,
                'limit': 0,
                'key': 0,
            }
        ],
    }
    assert refused_entry == diagnostic
    # A measured refusal keeps its quantum and failed case; an earlier one keeps
    # where it is in the model.
    where = (
        {
            'q': 1,
            'cases': [{'state': [['upgrade', 'nodes', 'B']], 'study': None, 'case': 0}],
        }
        if form == 'measured'
        else {
            'places': [
                [
                    'questions',
                    'operating',
                    'questions',
                    'refused',
                    'forwarding',
                    'table',
                ]
            ]
        }
    )
    assert {key: value for key, value in refused_entry.items() if key != 'message'} == {
        'kind': 'gate_refused',
        'at': 10,
        'question': 'operating/refused',
        **where,
    }


@pytest.mark.parametrize('damaged', ['label', 'unnamed'])
def test_attachment_refuses_invalid_gate_evidence(damaged):
    doc = maintenance_document()
    doc['maintenance']['upgrade']['windows'] = [{'start': 10, 'end': 200}]
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    check = {
        'kind': 'gate_refused',
        'at': 10,
        'question': 'operating/one-more',
        'message': 'unproved',
        'q': 1,
        'cases': [{'state': [], 'study': 'any-link', 'case': 1}],
    }
    result = run(request, gate=lambda _: (check,))
    n.attach(model, request, result)
    bad = dict(check)
    if damaged == 'label':
        bad['cases'] = ['case-1']
    else:
        del bad['question']
    (study,) = result.studies
    (row,) = study.runs
    row = replace(row, run={**row.run, 'reason': {'kind': 'gate', 'checks': [bad]}})
    with pytest.raises(ValueError, match=r'/run/reason/checks/0/(cases|question)'):
        n.attach(
            model, request, replace(result, studies=(replace(study, runs=(row,)),))
        )


def test_gate_rejects_an_unasked_question_and_requires_a_tuple():
    model = n.build_model(maintenance_document())
    request = n.ask(model, 'time')
    with pytest.raises(TypeError, match='must return a GateResult tuple'):
        run(request, gate=lambda _: None)
    with pytest.raises(ValueError, match="unrequested question 'operating/other'"):
        run(
            request,
            gate=lambda _: (
                {
                    'kind': 'gate_refused',
                    'at': 10,
                    'question': 'operating/other',
                    'message': 'unproved',
                    'q': 1,
                    'cases': [],
                },
            ),
        )


@pytest.mark.parametrize('kind', ['runtime', 'budget', 'module-refusal'])
def test_callback_exception_is_not_a_time_result(kind):
    from netlab_sim._base.core import Environment
    from netlab_sim._model.network import Network
    from netlab_sim._runtime.simulation import BudgetExceeded, Simulation

    doc = maintenance_document()
    doc['maintenance']['upgrade']['windows'] = [{'start': 10, 'end': 200}]
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    marker = (
        n.Refused((n.Refusal('missing-fact', 'callback failure'),))
        if kind == 'module-refusal'
        else RuntimeError('callback failure')
    )
    errors = []

    def fail(_):
        if kind == 'budget':
            nested = Simulation(Environment(), Network(), event_budget=0)
            nested.at(0, lambda: None)
            try:
                nested.run()
            except BudgetExceeded as issue:
                errors.append(issue)
                raise
        raise marker

    with pytest.raises(BudgetExceeded if kind == 'budget' else type(marker)) as caught:
        run(request, gate=fail)
    assert caught.value is (errors[0] if kind == 'budget' else marker)


@pytest.mark.parametrize(
    'duration,terminal',
    [
        (59, [(59, 'task_end')]),
        (60, []),
        (61, [(60, 'task_still_running')]),
    ],
)
def test_work_ending_exactly_at_horizon_fits(duration, terminal):
    doc = maintenance_document()
    plan = doc['maintenance']['upgrade']
    plan.pop('gate')
    plan.update(select={'nodes': 'B'}, duration=duration)
    doc['questions']['time']['horizon'] = 60
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (study,) = n.attach(model, request, run(request)).studies
    assert [(e['instant'], e['kind']) for e in study.runs[0].events] == [
        (0, 'task_start'),
        *terminal,
    ]


def test_one_slot_plan_does_not_batch_starts_across_the_wait():
    doc = maintenance_document()
    plan = doc['maintenance']['upgrade']
    plan.pop('gate')
    for node in 'BCE':
        doc['network']['nodes'][node]['attrs']['site'] = (
            'west' if node != 'E' else 'east'
        )
    doc['domains']['west'] = {'nodes': ['B', 'C'], 'max_unavailable': {'nodes': 1}}
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (study,) = n.attach(model, request, run(request)).studies
    starts = [e for e in study.runs[0].events if e['kind'] == 'task_start']
    assert [(event['instant'], event['element']['task'][-1]) for event in starts] == [
        (0, 'B'),
        (0, 'E'),
        (60, 'C'),
    ]
    first, second, _ = starts
    wait = study.runs[0].events[1]
    assert (wait['instant'], wait['kind'], wait['element']['task'][-1]) == (
        0,
        'task_wait',
        'C',
    )
    assert first['change'] == hard_drain('B')
    assert second['change'] == hard_drain('B', 'E')


@pytest.mark.parametrize(
    'written,exact',
    [
        ((1, 0.1), (1, Fraction(1, 10))),
        (
            (1_000_000_000_000_000_101, 1.0000000000000001e18),
            (1_000_000_000_000_000_101, 1_000_000_000_000_000_100),
        ),
    ],
    ids=['non-dyadic', 'same-binary64-spelling'],
)
def test_model_maintenance_orders_exact_numeric_ranks(written, exact):
    doc = maintenance_document()
    plan = doc['maintenance']['upgrade']
    del plan['gate']
    plan.update(
        select={'nodes': ['B', 'C']},
        duration=0.1,
        windows=[{'start': 0.1, 'end': 0.3}],
    )
    doc['domains']['west'] = {'nodes': ['B', 'C'], 'max_unavailable': {'nodes': 1}}
    for node, rank in zip('BC', written, strict=True):
        doc['network']['nodes'][node]['attrs'] = {'site': 'west', 'rank': rank}
    doc['questions']['time']['horizon'] = 0.4
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (bound,) = request.time.maintenance
    assert {task.identity[-1]: task.rank for task in bound.tasks} == {
        node: (rank,) for node, rank in zip('BC', exact, strict=True)
    }
    (study,) = n.attach(model, request, run(request)).studies
    (row,) = study.runs
    assert row.covered == (0, Fraction(2, 5))
    assert [
        (e['instant'], e['kind'], e['element']['task'][-1])
        for e in row.events
        if e['kind'] in {'task_start', 'task_end'}
    ] == [
        (Fraction(1, 10), 'task_start', 'C'),
        (Fraction(1, 5), 'task_end', 'C'),
        (Fraction(1, 5), 'task_start', 'B'),
        (Fraction(3, 10), 'task_end', 'B'),
    ]


def test_gate_admits_from_proposed_failures_and_withdrawal():
    doc = maintenance_document()
    doc['network']['nodes']['X'] = dict(doc['network']['nodes']['D'])
    doc['network']['links']['spur'] = {
        'ends': ['A', 'X'],
        'capacity': 10,
        'metric': 1,
    }
    doc['health'] = passing('links', 'spur', 0)
    doc['failures']['drop-spur'] = {'links': 'spur', 'effect': 'drop'}
    doc['questions']['time']['outages'] = [
        {'failures': 'cd', 'start': 0, 'end': 30},
        {'failures': 'drop-spur', 'start': 0, 'end': 30},
    ]
    model = n.build_model(doc)
    request = n.ask(model, 'time')

    def gate(call):
        proposed = call.states[0][1]
        cut = {model.links.addresses[row] for row in proposed.failures.links}
        drained_links = {
            model.links.addresses[row] for row in proposed.drains.exclude.links
        }
        drained_nodes = {
            model.nodes.addresses[row] for row in proposed.drains.exclude.nodes
        }
        if call.time == 0:
            assert cut == {'C-D'} and drained_links == {'spur'}
            assert call.candidate.identity[-1] in drained_nodes
        surviving = tuple(
            node
            for node in 'BCE'
            if node not in drained_nodes
            and not {f'A-{node}', f'{node}-D'}.intersection(cut | drained_links)
        )
        return gold_violations(call, surviving, ('spur',))

    (study,) = n.attach(model, request, run(request, gate=gate)).studies
    first = next(
        event for event in study.runs[0].events if event['kind'] == 'task_start'
    )
    assert (first['instant'], first['element']['task'][-1]) == (0, 'C')
    assert study.value('lost', 0) == 0


def rail_document(nodes, links, failures, maintenance, outages):
    """l3 rides one segment with two rails and is down only when both are.

    d crosses only l3, so the gate's single-rail cut loses d exactly when the
    state it is asked on already has rail 2 down.
    """
    timers = {'detection_time': 0, 'fib_update_time': 0}
    return {
        'units': {'resolution': 1, 'time': 's'},
        'physical': {
            'DC1': {},
            'DC2': {},
            'path-a': {'ends': ['DC1', 'DC2'], 'physical': {'rail': {'count': 2}}},
            'route': {'segments': ['path-a']},
        },
        'network': {
            'nodes': {
                'r1': {'location': 'DC1', **timers},
                'r2': {'location': 'DC2', **timers},
                **{name: {**node, **timers} for name, node in nodes.items()},
            },
            'links': {
                'l3': {'ends': ['r1', 'r2'], 'capacity': 10, 'via': 'route'},
                **links,
            },
        },
        'domains': {
            'net': {
                'nodes': '**',
                'spf_delay': 0,
                'forwarding': {'routing': 'shortest_paths', 'admission': 'none'},
                'drain': {'hard': 'exclude'},
            }
        },
        'demands': {'d': {'source': 'r1', 'destination': 'r2', 'rate': 5}},
        'failures': {
            'one-rail': {'physical': ['path-a/rail[1]', 'path-a/rail[2]'], 'any': 1},
            'rail2': {'physical': 'path-a/rail[2]'},
            **failures,
        },
        'maintenance': maintenance,
        'questions': {
            'policy': {
                'questions': {
                    'one': {
                        'type': 'placement',
                        'demands': 'd',
                        'failures': ['one-rail'],
                        'max_loss': 0,
                    }
                }
            },
            't': {
                'type': 'loss_over_time',
                'demands': 'd',
                'horizon': 40,
                'maintenance': list(maintenance),
                'outages': outages,
            },
        },
    }


def rail_gate(model, calls):
    """Ask `policy/one` on the proposed state and read which cases take l3 down."""
    (l3,) = model.links.rows(('l3',))

    def causes(case):
        return tuple(
            sorted(
                (fault.start, fault.end, name)
                for fault in case.causes
                for _, (name, _, _) in fault.causes
            )
        )

    def gate(call):
        if call.candidate is None:
            assert call.case == call.states[0][1]
        (study,) = n.ask(model, 'policy/one', base=call.states[0][1]).studies
        cut = tuple(
            i
            for i in range(len(study.cases.causes))
            if l3 in study.cases.links.targets_at(i)
        )
        calls.append(
            (
                call.time,
                None if call.candidate is None else call.candidate.identity[-1],
                causes(call.case),
                causes(call.states[0][1]),
                cut,
            )
        )
        if not cut:
            return ()
        return (
            {
                'question': 'policy/one',
                'at': call.time,
                'violations': tuple(
                    {
                        'state': call.states[0][1].drains.tasks,
                        'study': 'one-rail',
                        'case': case,
                        'bound': 'max_loss',
                        'value': 5,
                        'limit': 0,
                    }
                    for case in cut
                ),
            },
        )

    return gate


def test_a_second_rail_down_in_a_later_phase_changes_the_gate():
    # One working rail still carries all 5. Only at 300 would a third cut
    # take the last rail, even though l3 looks the same at 150 and 300.
    first = {
        'select': {'physical': 'path-a/rail[1]'},
        'duration': 400,
        'phases': [
            {'effect': 'down'},
            {'after': 100, 'drain': 'soft'},
            {'after': 300, 'effect': 'down'},
        ],
        'gate': ['policy'],
    }
    second = {
        'select': {'physical': 'path-a/rail[2]'},
        'duration': 300,
        'phases': [{'effect': 'down'}],
        'windows': [{'start': 150, 'end': 1000}],
        'gate': ['policy'],
    }
    doc = rail_document({}, {}, {}, {'a': first, 'x': second}, [])
    doc['physical']['path-a']['physical']['rail']['count'] = 3
    doc['failures']['one-rail']['physical'].append('path-a/rail[3]')
    doc['domains']['net']['drain']['soft'] = {'metric': 100}
    doc['questions']['t']['horizon'] = 1000
    model = n.build_model(doc)
    request = n.ask(model, 't')
    check = rail_gate(model, [])

    def gate(call):
        for at, case in call.states:
            if result := check(replace(call, time=at, case=case, states=((at, case),))):
                return result
        return ()

    (study,) = n.attach(model, request, run(request, gate=gate)).studies
    events = study.runs[0].events
    assert [e['instant'] for e in events if e['kind'] == 'task_start'] == [0, 400]
    wait = next(e for e in events if e['instant'] == 150)
    (check_row,) = wait['reason']['checks']
    assert check_row['at'] == 300
    assert [v['value'] for v in check_row['violations']] == [5]


def test_outage_at_zero_joins_each_run_case_as_in_the_static_case():
    """Either rail alone leaves l3 up; both together take it down.

    The fixed outage on rail 1 is active at zero, so every run's source case,
    the control's included, lists it, and the run that picks rail 2 has l3 down.
    """
    rail1 = {
        'failure': 'rail1',
        'effect': 'down',
        'element': {'physical': 'path-a/rail[1]'},
    }
    rail2 = {
        'failure': 'rail2',
        'effect': 'down',
        'element': {'physical': 'path-a/rail[2]'},
    }
    doc = rail_document(
        {},
        {},
        {
            'rail1': {'physical': 'path-a/rail[1]'},
            'both': {'modes': [{'weight': 1, 'failures': ['rail1', 'rail2']}]},
        },
        {},
        [{'failures': 'rail1', 'start': 0, 'end': 20}],
    )
    doc['questions']['t']['failures'] = ['rail2']
    doc['questions']['s'] = {
        'type': 'placement',
        'demands': 'd',
        'failures': ['both', 'rail1'],
    }
    model = n.build_model(doc)
    request = n.ask(model, 't')
    (study,) = projected_studies(model, n.attach(model, request, run(request)))
    control, cut = study['runs']
    assert control['context']['control'] is True and 'control' not in cut['context']
    assert control['case'] == source_case(causes=(rail1,), chance=0)
    assert cut['case'] == source_case(links=('l3',), causes=(rail1, rail2), chance=1)
    outage = {'cause': rail1, 'interval': [0, 20]}
    assert [(e['instant'], e['kind'], e['cause']) for e in control['events']] == [
        (0, 'outage_start', outage),
        (20, 'outage_end', outage),
    ]
    # Sim runs the same joint state: d loses its 5 while l3 is down.
    assert [
        (r['loss'][0]['volume'], r['downtime'][0]['duration']) for r in study['runs']
    ] == [
        (0, 0),
        (100, 20),
    ]
    # The static cases of the same causes have the same consequences.
    both, alone = n.ask(model, 's').studies
    assert model.links.address(both.cases.links.targets_at(1)) == ['l3']
    assert n.cause_labels(model, both.cases.causes[1]) == (
        ('rail1', 'path-a/rail[1]'),
        ('rail2', 'path-a/rail[2]'),
    )
    assert model.links.address(alone.cases.links.targets_at(0)) == []
    assert n.cause_labels(model, alone.cases.causes[0]) == (
        ('rail1', 'path-a/rail[1]'),
    )


def test_running_gate_sees_a_cause_that_leaves_forwarding_unchanged():
    model = n.build_model(
        rail_document(
            {'spare': {}},
            {},
            {},
            {
                'work': {
                    'select': {'nodes': 'spare'},
                    'duration': 30,
                    'phases': [{'drain': 'hard'}],
                    'gate': ['policy'],
                }
            },
            [{'failures': 'rail2', 'start': 10, 'end': 20}],
        )
    )
    request = n.ask(model, 't')
    calls = []
    result = run(request, gate=rail_gate(model, calls), outputs=Outputs(delivery=True))
    # Rail 2 alone leaves l3 up, yet the running gate must see it: one more
    # rail then cuts l3, case 1.
    rail2 = ((10, 40, 'rail2'),)
    assert calls == [
        (0, 'spare', (), (), ()),
        (10, None, rail2, rail2, (1,)),
        (20, None, (), (), ()),
    ]
    # Forwarding changes only when the drain of spare ends at 30.
    (study,) = n.attach(model, request, result).studies
    assert [
        (item['interval'], item['delivered']) for item in study.runs[0].delivery
    ] == [((0, 40), 5)]


def test_cases_handed_to_a_gate_carry_the_producing_model():
    # NetLab-Model makes every case that the gate sees, the empty one at zero
    # included, and records its model in it. It accepts each as the base of a
    # question on that model and refuses a nonempty one on another model. The
    # empty case fits any model.
    doc = rail_document(
        {'spare': {}},
        {},
        {},
        {
            'work': {
                'select': {'nodes': 'spare'},
                'duration': 30,
                'phases': [{'drain': 'hard'}],
                'gate': ['policy'],
            }
        },
        [{'failures': 'rail2', 'start': 10, 'end': 20}],
    )
    model = n.build_model(doc)
    doc['demands']['d']['rate'] = 4
    other = n.build_model(doc)
    identity = n.TimeCaseResolver(model).resolve(()).model
    assert identity is not None
    seen = []

    def gate(call):
        for case in (call.case, call.states[0][1]):
            assert case.model == identity
            assert {e.model for e in case.causes} <= {identity}
            assert {e.model for e, _ in (*case.tasks, *case.reactions)} <= {identity}
            n.ask(model, 'policy/one', base=case)
            if case.causes or case.tasks:
                with pytest.raises(n.Refused, match='not resolved on this model'):
                    n.ask(other, 'policy/one', base=case)
        seen.append((call.time, len(call.case.causes), len(call.case.tasks)))
        return ()

    run(n.ask(model, 't'), gate=gate)
    assert seen == [(0, 0, 0), (10, 1, 1), (20, 0, 1)]


def test_second_task_on_a_drained_node_leaves_the_network_alone(monkeypatch):
    from netlab_sim._adapter import ModelNetwork

    applied = []
    apply = ModelNetwork.apply

    def record(self, case, network, flows=None):
        assert flows is None
        applied.append(tuple(task[0] for task in case.drains.tasks))
        apply(self, case, network, flows)

    monkeypatch.setattr(ModelNetwork, 'apply', record)
    model = n.build_model(
        rail_document(
            {'spare': {'attrs': {'first': 1, 'second': 2}}},
            {},
            {},
            {
                'early': {
                    'select': {'nodes': 'spare'},
                    'duration': 25,
                    'phases': [{'drain': 'hard'}],
                    'order': ['attrs.first'],
                    'gate': ['policy'],
                },
                'late': {
                    'select': {'nodes': 'spare'},
                    'duration': 7,
                    'phases': [{'drain': 'hard'}],
                    'order': ['attrs.second'],
                    'windows': [{'start': 5, 'end': 20}],
                },
            },
            [],
        )
    )
    request = n.ask(model, 't')
    calls = []
    result = run(request, gate=rail_gate(model, calls), outputs=Outputs(delivery=True))
    (study,) = n.attach(model, request, result).studies
    (row,) = study.runs
    # spare is drained from 0 to 25. late works on it from 5 to 12 and changes
    # only who holds the drain: the network is configured at 0 and 25 alone.
    assert [
        (e['instant'], e['kind'], e['element']['task'][0])
        for e in row.events
        if e['kind'] in {'task_start', 'task_end'}
    ] == [
        (0, 'task_start', 'early'),
        (5, 'task_start', 'late'),
        (12, 'task_end', 'late'),
        (25, 'task_end', 'early'),
    ]
    assert applied == [('early',), ()]
    assert [(item['interval'], item['delivered']) for item in row.delivery] == [
        ((0, 40), 5),
    ]


def test_window_opens_when_a_cleared_cause_leaves_forwarding_unchanged():
    ranked = {'phases': [{'drain': 'hard'}], 'order': ['attrs.rank']}
    model = n.build_model(
        rail_document(
            {'x': {'attrs': {'rank': 1}}, 'y': {'attrs': {'rank': 2}}},
            {'xy': {'ends': ['x', 'y'], 'capacity': 10}},
            {'wire': {'links': 'xy'}},
            {
                'early': {
                    'select': {'nodes': 'x'},
                    'duration': 35,
                    'gate': ['policy'],
                    **ranked,
                },
                'late': {
                    'select': {'nodes': 'y'},
                    'duration': 5,
                    'windows': [{'start': 20, 'end': 30}],
                    **ranked,
                },
            },
            [
                {'failures': 'rail2', 'start': 10, 'end': 20},
                {'failures': 'wire', 'start': 10, 'end': 38},
            ],
        )
    )
    request = n.ask(model, 't')
    calls = []
    (study,) = n.attach(
        model, request, run(request, gate=rail_gate(model, calls))
    ).studies
    (row,) = study.runs
    # Rail 2 ends at 20 while the x-y wire stays down: forwarding is unchanged,
    # the running gate holds again and y starts at the opening of its window.
    both = ((10, 40, 'rail2'), (10, 40, 'wire'))
    wire = ((10, 40, 'wire'),)
    assert calls == [
        (0, 'x', (), (), ()),
        (10, None, both, both, (1,)),
        (20, None, wire, wire, ()),
        (20, 'y', wire, wire, ()),
        (25, None, wire, wire, ()),
    ]
    assert [
        (e['instant'], e['element']['task'][-1])
        for e in row.events
        if e['kind'] == 'task_start'
    ] == [(0, 'x'), (20, 'y')]


def test_simultaneous_task_end_rows_keep_typed_target_order_past_nine():
    doc = model_document(
        ('A-N',),
        horizon=11,
        fib=0,
        demands={'d': {'source': 'A', 'destination': 'N', 'rate': 1}},
    )
    doc['network']['nodes']['work'] = {
        'count': 12,
        'detection_time': 0,
        'fib_update_time': 0,
    }
    doc['domains']['net']['drain'] = {'hard': 'exclude'}
    doc['maintenance'] = {
        'work': {
            'select': {'nodes': [f'work[{i}]' for i in range(1, 13)]},
            'duration': 5,
            'phases': [{'drain': 'hard'}],
        }
    }
    doc['questions']['time']['maintenance'] = ['work']
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (study,) = n.attach(model, request, run(request)).studies
    ends = [event for event in study.runs[0].events if event['kind'] == 'task_end']
    assert [(event['position'], event['element']['task'][-1]) for event in ends] == [
        (i, f'work[{i}]') for i in range(1, 13)
    ]
    assert all(event['batch'] == 1 for event in ends[1:])


def test_two_slot_ranked_starts_preserve_each_competing_transition():
    doc = maintenance_document()
    plan = doc['maintenance']['upgrade']
    plan.pop('gate')
    doc['domains']['west'] = {'nodes': ['B', 'C', 'E'], 'max_unavailable': {'nodes': 2}}
    for rank, node in enumerate('ECB', 1):
        doc['network']['nodes'][node]['attrs'] = {'rank': rank, 'site': 'west'}
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (study,) = n.attach(model, request, run(request)).studies
    e, c, b = [row for row in study.runs[0].events if row['instant'] == 0]
    assert [
        (row['position'], row['element']['task'][-1], row['kind']) for row in (e, c, b)
    ] == [(1, 'E', 'task_start'), (2, 'C', 'task_start'), (3, 'B', 'task_wait')]
    assert e['change'] == hard_drain('E')
    assert c['change'] == hard_drain('C', 'E')
    assert b['reason'] == dict(
        kind='limits', of='nodes', domain='west', limit=2, usage=2
    )


@pytest.mark.parametrize('waiting', ['B', 'C'])
def test_independent_start_and_wait_rows_share_typed_target_order(waiting):
    doc = maintenance_document()
    starting = [node for node in 'BCE' if node != waiting]
    doc['maintenance'] = {
        'early': {
            'select': {'nodes': starting},
            'phases': [{'drain': 'hard'}],
            'duration': 60,
        },
        'later': {
            'select': {'nodes': waiting},
            'phases': [{'drain': 'hard'}],
            'duration': 60,
            'windows': [{'start': 10, 'end': 100}],
        },
    }
    doc['questions']['time']['maintenance'] = ['later', 'early']
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (study,) = n.attach(model, request, run(request)).studies
    at_zero = [event for event in study.runs[0].events if event['instant'] == 0]
    assert [
        (row['position'], row['element']['task'][-1], row['kind']) for row in at_zero
    ] == [
        (i, node, 'task_wait' if node == waiting else 'task_start')
        for i, node in enumerate('BCE', 1)
    ]
    first, second = [row for row in at_zero if row['kind'] == 'task_start']
    if waiting == 'B':
        assert first['change'] == hard_drain(*starting)
        assert second['batch'] == first['position']
        assert 'change' not in second
    else:
        assert first['change'] == hard_drain('B')
        assert second['change'] == hard_drain('B', 'E')
        assert 'batch' not in second


@pytest.mark.parametrize('ranks,case_at_wait', [('BCE', ('B',)), ('BEC', ('B', 'E'))])
def test_overlapping_limits_keep_the_case_at_the_wait(ranks, case_at_wait):
    doc = maintenance_document()
    plan = doc['maintenance']['upgrade']
    plan.pop('gate')
    doc['domains']['west'] = {'nodes': ['B', 'C'], 'max_unavailable': {'nodes': 1}}
    doc['domains']['red'] = {'nodes': ['C', 'E'], 'max_unavailable': {'nodes': 1}}
    for rank, node in enumerate(ranks, 1):
        doc['network']['nodes'][node]['attrs'] = {
            'rank': rank,
            'rack': 'blue' if node == 'B' else 'red',
            'site': 'east' if node == 'E' else 'west',
        }
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (study,) = n.attach(model, request, run(request)).studies
    rows = [event for event in study.runs[0].events if event['instant'] == 0]
    assert [row['element']['task'][-1] for row in rows] == list(ranks)
    active = ()
    changes = {}
    for row in rows:
        if row['kind'] == 'task_wait':
            assert active == case_at_wait
            assert row['reason'] in [
                dict(kind='limits', of='nodes', domain=d, limit=1, usage=1)
                for d in (['west'] if ranks == 'BCE' else ['red', 'west'])
            ]
        elif 'batch' in row:
            assert changes[row['batch']] == active == ('B', 'E')
        else:
            active = changes[row['position']] = row['change']['drained']['hard'][
                'nodes'
            ]
    assert active == ('B', 'E')
    assert ['batch' in row for row in rows] == (
        [False, False, False] if ranks == 'BCE' else [False, True, False]
    )


@pytest.mark.parametrize(
    'scenario', ['four-targets', 'wait-plan-first', 'start-plan-first']
)
def test_all_ready_observations_sort_by_target_then_kind_then_cause(scenario):
    doc = maintenance_document()
    doc['questions']['time']['horizon'] = 30
    if scenario == 'four-targets':
        plan = doc['maintenance']['upgrade']
        plan.pop('gate')
        doc['domains']['west'] = {
            'nodes': ['B', 'C', 'E'],
            'max_unavailable': {'nodes': 2},
        }
        for node in 'BCE':
            doc['network']['nodes'][node]['attrs']['site'] = 'west'
        doc['network']['nodes']['Z'] = dict(doc['network']['nodes']['D'])
        waiting_target, waiting_plan = 'Z', 'a-wait'
        expected = [
            (node, kind)
            for node, kind in zip(
                'BCEZ',
                ('task_start', 'task_start', 'task_wait', 'task_wait'),
                strict=True,
            )
        ]
    else:
        starting_plan, waiting_plan = (
            ('z-start', 'a-wait')
            if scenario == 'wait-plan-first'
            else ('a-start', 'z-wait')
        )
        doc['maintenance'] = {
            starting_plan: {
                'select': {'nodes': 'B'},
                'phases': [{'drain': 'hard'}],
                'duration': 60,
            }
        }
        waiting_target = 'B'
        expected = [('B', 'task_start'), ('B', 'task_wait')]
    doc['maintenance'][waiting_plan] = {
        'select': {'nodes': waiting_target},
        'phases': [{'drain': 'hard'}],
        'duration': 5,
        'windows': [{'start': 100, 'end': 120}],
    }
    doc['questions']['time']['maintenance'] = list(reversed(doc['maintenance']))
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (study,) = n.attach(model, request, run(request)).studies
    rows = study.runs[0].events
    assert [
        (row['element']['task'][-1], row['kind']) for row in rows if row['instant'] == 0
    ] == expected
    if scenario != 'four-targets':
        assert [
            (row['element']['task'][-1], row['kind'])
            for row in rows
            if row['instant'] == 30
        ] == [
            ('B', 'task_never_started'),
            ('B', 'task_still_running'),
        ]


@pytest.mark.parametrize(
    'outages,delay,withdrawals,lost',
    [
        ([(1, 5), (7, 10)], 1, [(2, 5), (8, 10)], 10),
        ([(1, 3), (3, 5)], 3, [(4, 5)], 15),
    ],
    ids=['separate-drops', 'continuous-drop'],
)
def test_health_clock_preserves_authored_intervals(outages, delay, withdrawals, lost):
    doc = model_document(horizon=12, fib=0)
    doc['health'] = passing('nodes', 'B', delay)
    doc['domains']['net']['drain'] = {'hard': 'exclude'}
    doc['failures'] = {'blackhole': {'nodes': 'B', 'effect': 'drop'}}
    doc['questions']['time']['outages'] = [
        {'failures': 'blackhole', 'start': start, 'end': end} for start, end in outages
    ]
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    (study,) = projected_studies(model, n.attach(model, request, run(request)))
    (row,) = study['runs']
    assert row['loss'][0]['volume'] == lost
    events = row['events']
    assert all(
        event['cause']['cause']
        == {
            'failure': 'blackhole',
            'effect': 'drop',
            'element': {'node': 'B'},
        }
        for event in events
        if event['kind'].startswith('outage_')
    )
    assert [
        (event['instant'], event['kind'], event['cause'])
        for event in events
        if event['kind'] in {'health_phase', 'health_end'}
    ] == [
        item
        for start, end in withdrawals
        for item in (
            (start, 'health_phase', 'silent'),
            (end, 'health_end', 'silent'),
        )
    ]
    assert [
        (event['instant'], event['kind'], event['cause']['interval'])
        for event in events
        if event['kind'].startswith('outage_')
    ] == sorted(
        item
        for start, end in outages
        for item in (
            (start, 'outage_start', [start, end]),
            (end, 'outage_end', [start, end]),
        )
    )


def test_future_gate_refusal_records_its_own_instant_and_stops_at_admission():
    doc = maintenance_document()
    plan = doc['maintenance']['upgrade']
    plan['select'] = {'nodes': 'B'}
    plan['windows'] = [{'start': 10, 'end': 200}]
    plan['phases'].append({'after': 2.5, 'effect': 'down'})
    model = n.build_model(doc)
    request = n.ask(model, 'time')

    def refusal(at):
        return (
            {
                'kind': 'gate_refused',
                'at': at,
                'question': 'operating/one-more',
                'message': 'unproved',
                'q': 1,
                'cases': ({'state': (), 'study': 'any-link', 'case': 1},),
            },
        )

    def gate(call):
        assert [at for at, _ in call.states] == [10, Fraction(25, 2)]
        at, case = call.states[1]
        assert [model.nodes.addresses[i] for i in case.failures.nodes] == ['B']
        return refusal(at)

    with pytest.raises(ValueError, match='projected instant'):
        run(request, gate=lambda _: refusal(11))
    result = run(request, gate=gate)
    raw = result.studies[0].runs[0]
    assert raw.run['reason']['checks'][0]['at'] == Fraction(25, 2)
    answer = n.attach(model, request, result)
    row = answer.studies[0].runs[0]
    assert (row.run['status'], row.covered) == ('gate_refused', (0, 10))
    assert row.run['reason']['checks'][0]['at'] == '25/2'
    (study,) = projected_studies(model, answer)
    assert study['runs'][0]['run']['reason']['checks'][0]['at'] == '25/2'


def outcome(doc, **options):
    """The run of a document with one run, and its total loss."""
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    outputs = options.pop('outputs', Outputs(delivery=True))
    result = run(request, outputs=outputs, **options)
    (study,) = n.attach(model, request, result).studies
    (row,) = study.runs
    return row, study.value('lost', 0)


def delivered(row, demand):
    """``(start, end, delivered)`` of one demand, equal neighbours joined."""
    spans = []
    for item in row.delivery:
        if item['leaf']['demand'] != demand:
            continue
        (start, end), amount = item['interval'], item['delivered']
        if spans and spans[-1][1:] == (start, amount):
            start = spans.pop()[0]
        spans.append((start, end, amount))
    return spans


def lost_volume(row, demand):
    return sum(
        (end - start) * (item['offered'] - item['delivered'])
        for item in row.delivery
        if item['leaf']['demand'] == demand
        for start, end in [item['interval']]
    )


def work_on(doc, *works):
    """Plans ``(select, drain, duration)``, each with one work from the start."""
    doc['maintenance'] = {
        f'w{i}': {'select': select, 'phases': [{'drain': drain}], 'duration': duration}
        for i, (select, drain, duration) in enumerate(works)
    }
    doc['questions']['time']['maintenance'] = list(doc['maintenance'])
    return doc


@pytest.mark.parametrize(
    'kind,target,delay,end,loss,installed',
    [
        ('nodes', 'B', 30, None, 5 * 30, Fraction('30.2')),
        # The drained port stops its own traffic until A installs the new table.
        ('links', 'B-D', 30, None, 5 * 30 + 1, Fraction('30.2')),
        ('links', 'B-D', 3, None, 5 * 3 + 1, Fraction('3.2')),
        ('nodes', 'B', None, None, 5 * 60, None),
        ('nodes', 'B', 3, 2, 5 * 2, None),
    ],
)
def test_a_drop_leaves_routing_alone_until_its_withdrawal_is_installed(
    kind, target, delay, end, loss, installed
):
    doc = model_document(horizon=60, fib=0.2)
    doc['failures'] = {'gray': {kind: target, 'effect': 'drop'}}
    doc['questions']['time']['outages'] = [
        {'failures': 'gray', 'start': 0, **({} if end is None else {'end': end})}
    ]
    if delay is not None:
        doc['health'] = passing(kind, target, delay)
        doc['domains']['net']['drain'] = {'hard': 'exclude'}
    row, lost = outcome(doc)
    assert lost == loss
    assert row.convergence.get('last_fib_update') == installed
    assert not any('down' in e.get('change', {}) for e in row.events)


def test_a_dropping_node_loses_what_it_sends_and_what_is_sent_to_it():
    doc = model_document(horizon=10)
    doc['demands'].update(
        own={'source': 'B', 'destination': 'D', 'rate': 2},
        to_b={'source': 'A', 'destination': 'B', 'rate': 1},
    )
    doc['failures'] = {'gray': {'nodes': 'B', 'effect': 'drop'}}
    doc['questions']['time']['outages'] = [{'failures': 'gray', 'start': 0}]
    row, _ = outcome(doc)
    assert {d: lost_volume(row, d) for d in ('d', 'own', 'to_b')} == {
        'd': 5 * 10,
        'own': 2 * 10,
        'to_b': 1 * 10,
    }


@pytest.mark.parametrize('cause', ['drop', 'drain'])
def test_one_direction_of_a_link_leaves_the_other_working(cause):
    doc = model_document(
        ('A-B',),
        horizon=6,
        fib=0,
        demands={
            'go': {'source': 'A', 'destination': 'B', 'rate': 5},
            'back': {'source': 'B', 'destination': 'A', 'rate': 5},
        },
    )
    if cause == 'drop':
        doc['failures'] = {'gray': {'links': 'A-B', 'from': 'A', 'effect': 'drop'}}
        doc['questions']['time']['outages'] = [
            {'failures': 'gray', 'start': start, 'end': start + 2} for start in (1, 3)
        ]
        lost = (1, 5)
    else:
        doc['domains']['net']['drain'] = {'hard': 'exclude'}
        work_on(doc, ({'links': 'A-B', 'from': 'A'}, 'hard', 2))
        lost = (0, 2)
    row, total = outcome(doc)
    assert delivered(row, 'back') == [(0, 6, 5)]
    assert (*lost, 0) in delivered(row, 'go')
    assert total == lost_volume(row, 'go') == 5 * (lost[1] - lost[0])


def test_a_hard_node_drain_returns_its_own_traffic_after_the_table():
    doc = model_document(horizon=70, fib=0.2)
    doc['demands']['own'] = {'source': 'B', 'destination': 'D', 'rate': 2}
    doc['domains']['net']['drain'] = {'hard': 'exclude'}
    row, _ = outcome(work_on(doc, ({'nodes': 'B'}, 'hard', 60)))
    # A moves transit off B at once. B sends again once it has a new table.
    back = Fraction('60.2')
    assert delivered(row, 'd') == [(0, 70, 10)]
    assert delivered(row, 'own') == [(0, back, 0), (back, 70, 2)]


def test_a_hard_link_drain_costs_the_far_sender_one_table_installation():
    doc = model_document(horizon=70, fib=0.2)
    doc['domains']['net']['drain'] = {'hard': 'exclude'}
    row, lost = outcome(work_on(doc, ({'links': 'B-D'}, 'hard', 60)))
    assert delivered(row, 'd') == [(0, Fraction('0.2'), 5), (Fraction('0.2'), 70, 10)]
    assert lost == 1


@pytest.mark.parametrize('alone', [True, False])
def test_uneven_installation_loops_only_for_the_work_that_moves_traffic_back(alone):
    # A prefers B. B installs in 0.05 and A in 0.2. If only B-D costs more, B
    # sends back to A, which still sends to B. If both paths cost more, A stays.
    doc = model_document(horizon=120, fib=0.2)
    doc['network']['nodes']['B']['fib_update_time'] = 0.05
    doc['network']['links']['A-C']['metric'] = 2
    doc['domains']['net']['drain'] = {'soft': {'metric': 99}}
    work_on(doc, ({'links': ['B-D', 'C-D']}, 'soft', 60))
    if alone:
        doc['questions']['time']['maintenance'] = {'w0': {'any': 1}}
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    studies = n.attach(model, request, run(request)).studies
    assert [study.value('lost', 0) for study in studies] == (
        [10 * Fraction('0.15'), 0] if alone else [0]
    )


@pytest.mark.parametrize('spare,loss', [(60, (0, 0)), (40, (4 * 60, 4 * 10))])
def test_a_link_and_its_direction_raise_the_metric_once(spare, loss):
    # The wire costs 1 + 50 while drained: below 60, but not below 40. The spare
    # link takes 4 of 8. After 10 only the direction from A is still drained.
    doc = model_document(
        ('A-B',),
        horizon=80,
        fib=0,
        capacity=10,
        demands={
            'go': {'source': 'A', 'destination': 'B', 'rate': 8},
            'back': {'source': 'B', 'destination': 'A', 'rate': 8},
        },
    )
    doc['network']['links']['spare'] = {
        'ends': ['A', 'B'],
        'capacity': 4,
        'metric': spare,
    }
    doc['domains']['net']['drain'] = {'soft': {'metric': 50}}
    row, _ = outcome(
        work_on(
            doc,
            ({'links': 'A-B'}, 'soft', 10),
            ({'links': 'A-B', 'from': 'A'}, 'soft', 60),
        )
    )
    assert (lost_volume(row, 'go'), lost_volume(row, 'back')) == loss


@pytest.mark.parametrize('select', [{'nodes': 'B'}, {'links': 'A-B'}])
@pytest.mark.parametrize('other,loss', [(60, 0), (40, 4 * 60)])
def test_two_works_on_one_element_raise_its_metric_once_until_the_last_ends(
    select, other, loss
):
    # Through B the way costs 2, and 52 while either work runs. Past C it costs
    # one more than `other` and has room for 4 of 8.
    doc = model_document(horizon=80, fib=0, capacity=10)
    doc['demands']['d']['rate'] = 8
    doc['network']['links']['A-C'].update(metric=other, capacity=4)
    doc['domains']['net']['drain'] = {'soft': {'metric': 50}}
    row, lost = outcome(work_on(doc, (select, 'soft', 10), (select, 'soft', 60)))
    assert lost == loss
    if loss:
        assert delivered(row, 'd') == [(0, 60, 4), (60, 80, 8)]


def test_loss_counts_contention_but_not_a_failed_source():
    doc = model_document(
        ('A-B',),
        horizon=2,
        fib=0,
        capacity=10,
        demands={d: {'source': 'A', 'destination': 'B', 'rate': 8} for d in 'xy'},
    )
    doc['failures'] = {'source': {'nodes': 'A'}}
    doc['questions']['time']['outages'] = [{'failures': 'source', 'start': 1, 'end': 2}]
    # Each demand passes 5 of 8 for one second. Then the failed source excuses
    # both. The repair falls on the horizon and is not seen.
    row, lost = outcome(doc)
    assert lost == 6
    assert [
        (d['interval'], d['offered'], d['delivered'], d['loss'], d['excused'])
        for d in row.delivery
    ] == [((0, 1), 8, 5, {'capacity': 3}, 0)] * 2 + [((1, 2), 0, 0, {}, 8)] * 2
    assert [row['volume'] for row in row.loss] == [3, 3]
    assert [row['duration'] for row in row.downtime] == [1, 1]
    assert row.peak['directions'] == ({'link': 'A-B', 'from': 'A'},)
    assert row.peak['start'] == 0
    assert [(e['instant'], e['kind']) for e in row.events] == [(1, 'outage_start')]


@pytest.mark.parametrize('bad', ['placement', 'load'])
def test_inconsistent_interval_is_an_internal_error(monkeypatch, bad):
    from netlab_sim._adapter import ModelNetwork
    from netlab_sim._model.state import FloatArray
    from netlab_sim._runtime.simulation import Simulation

    state_of = Simulation.state.fget
    schedule = ModelNetwork.schedule
    active = None

    def begin(model, sim, *args, **kwargs):
        nonlocal active
        scheduler = schedule(model, sim, *args, **kwargs)
        active = sim
        return scheduler

    def broken(sim):
        state = state_of(sim)
        if sim is not active:
            return state
        report = state.placement
        if bad == 'placement':
            key = next(iter(report.demands))
            row = report.demands[key]
            report = replace(
                report, demands=report.demands.set(key, replace(row, delivered=-1))
            )
        else:
            carried = FloatArray.from_iterable(c + 1 for c in report.capacity)
            report = replace(report, carried=carried)
        return replace(state, placement=report)

    monkeypatch.setattr(ModelNetwork, 'schedule', begin)
    monkeypatch.setattr(Simulation, 'state', property(broken))
    doc = model_document(horizon=2, fib=0)
    doc['domains']['net']['forwarding']['admission'] = 'controlled'
    model = n.build_model(doc)
    with pytest.raises(RuntimeError, match=f'inconsistent {bad}'):
        run(n.ask(model, 'time'))


def test_overlapping_failures_of_both_ends_excuse_their_whole_union():
    doc = model_document(horizon=6, fib=0)
    doc['failures'] = {'source': {'nodes': 'A'}, 'sink': {'nodes': 'D'}}
    doc['questions']['time']['outages'] = [
        {'failures': 'source', 'start': 1, 'end': 4},
        {'failures': 'source', 'start': 2, 'end': 3},
        {'failures': 'sink', 'start': 3, 'end': 5},
    ]
    row, lost = outcome(doc)
    assert lost == 0
    assert [item['duration'] for item in row.downtime] == [0]
    assert [item['interval'] for item in row.delivery if item['excused'] == 10] == [
        (1, 5),
    ]
    assert delivered(row, 'd') == [(0, 1, 10), (1, 5, 0), (5, 6, 10)]


def test_a_failed_transit_node_does_not_excuse_the_traffic():
    doc = model_document(('A-B', 'B-D'), fib=0)
    doc['failures'] = {'transit': {'nodes': 'B'}}
    doc['questions']['time']['outages'] = [{'failures': 'transit', 'start': 0}]
    row, lost = outcome(doc)
    assert lost == 1
    assert row.downtime[0]['duration'] == Fraction('0.1')
    (item,) = row.delivery
    assert (item['offered'], item['delivered'], item['excused']) == (10, 0, 0)


@pytest.mark.parametrize('seed', range(3))
def test_random_overlapping_outages_lose_the_union_of_their_intervals(seed):
    rng = random.Random(seed)
    doc = model_document(
        ('A-B',),
        horizon=60,
        fib=0,
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': 5}},
    )
    doc['failures'] = {
        'cut': {'links': 'A-B'},
        'also-cut': {'links': 'A-B'},
        'gray': {'links': 'A-B', 'effect': 'drop'},
    }
    names = tuple(doc['failures'])
    outages = [
        (rng.choice(names), start, start + rng.randrange(1, 6))
        for start in (rng.randrange(55) for _ in range(15))
    ]
    doc['questions']['time']['outages'] = [
        {'failures': name, 'start': start, 'end': end} for name, start, end in outages
    ]
    row, lost = outcome(doc)
    broken = {t for _, start, end in outages for t in range(start, min(end, 60))}
    assert 10 < len(broken) < 50
    assert lost == 5 * len(broken)
    assert {
        t for a, b, amount in delivered(row, 'd') if not amount for t in range(a, b)
    } == broken


def test_a_failure_of_no_length_neither_cuts_nor_starts_a_health_deadline():
    doc = model_document(
        ('A-B',),
        horizon=16,
        fib=0,
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': 5}},
    )
    doc['network']['links']['A-B'].update(
        time_to_failure={'mean': 5, 'distribution': 'constant'},
        time_to_repair={'mean': 0, 'distribution': 'constant'},
    )
    doc['health'] = passing('links', 'A-B', 0)
    doc['domains']['net']['drain'] = {'hard': 'exclude'}
    doc['questions']['time'].update(
        random_failures={'links': 'A-B'}, seed=1, iterations=1
    )
    request = n.ask(n.build_model(doc), 'time')
    for row in time_runs(request, outputs=Outputs(delivery=True)):
        assert row.events == () and lost_volume(row, 'd') == 0


def test_the_event_budget_counts_up_to_the_last_event_and_no_further():
    doc = model_document(time='ms', horizon=100, fib=50)
    doc['failures'] = {'cut': {'links': 'B-D'}}
    doc['questions']['time']['outages'] = [{'failures': 'cut', 'start': 20}]
    free, _ = outcome(doc)
    stops = {}
    for budget in (8, 9, 10):
        row, lost = outcome(doc, event_budget=budget)
        assert lost == 250
        stops[budget] = row.run['status'], row.covered
        if budget > 8:
            assert (row.events, row.delivery) == (free.events, free.delivery)
    assert stops == {
        8: ('budget_exceeded', (0, 70)),
        9: ('converged', (0, 100)),
        10: ('converged', (0, 100)),
    }


def test_a_withdrawal_that_is_called_off_does_not_use_the_event_budget():
    # The drop ends at 3. Its withdrawal would have started at 6.
    doc = model_document(
        ('A-B',),
        horizon=10,
        fib=0,
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': 5}},
    )
    doc['failures'] = {'gray': {'links': 'A-B', 'effect': 'drop'}}
    doc['questions']['time']['outages'] = [{'failures': 'gray', 'start': 1, 'end': 3}]
    doc['health'] = passing('links', 'A-B', 5)
    doc['domains']['net']['drain'] = {'hard': 'exclude'}
    free, _ = outcome(doc)
    stops = {}
    for budget in (10, 11, 12):
        row, _ = outcome(doc, event_budget=budget)
        stops[budget] = row.run['status'], row.covered
        if budget > 10:
            assert (row.events, row.delivery) == (free.events, free.delivery)
    assert stops == {
        10: ('budget_exceeded', (0, 3)),
        11: ('converged', (0, 10)),
        12: ('converged', (0, 10)),
    }


def test_a_gate_sees_an_outage_that_starts_as_another_work_ends():
    doc = maintenance_document()
    doc['questions']['time']['outages'] = [{'failures': 'ae', 'start': 60, 'end': 70}]
    model = n.build_model(doc)
    request = n.ask(model, 'time')
    calls = []

    def gate(call):
        cut = {model.links.addresses[row] for row in call.case.failures.links}
        drained = {
            model.nodes.addresses[row] for row in call.states[0][1].drains.exclude.nodes
        }
        calls.append(
            (
                call.time,
                call.candidate and call.candidate.identity[-1],
                tuple(sorted(cut)),
                tuple(task.identity[-1] for task in call.admitted),
            )
        )
        return gold_violations(
            call,
            tuple(
                node
                for node in 'BCE'
                if node not in drained and not {f'A-{node}', f'{node}-D'} & cut
            ),
        )

    (study,) = n.attach(model, request, run(request, gate=gate)).studies
    (row,) = study.runs
    # Without C only the path through B is left. The path through E is cut
    # already, so E can go and C has to wait.
    assert (60, 'C', ('A-E',), ()) in calls
    assert [
        (e['instant'], e['kind'], e['element']['task'][-1])
        for e in row.events
        if e['kind'] in ('task_start', 'task_end')
    ] == [
        (0, 'task_start', 'B'),
        (60, 'task_end', 'B'),
        (60, 'task_start', 'E'),
        (120, 'task_end', 'E'),
        (120, 'task_start', 'C'),
        (180, 'task_end', 'C'),
    ]


def test_a_released_reaction_leaves_the_drain_of_a_running_work():
    doc = model_document(horizon=8, fib=0)
    doc['demands']['own'] = {'source': 'B', 'destination': 'D', 'rate': 2}
    doc['failures'] = {'gray': {'nodes': 'B', 'effect': 'drop'}}
    doc['health'] = passing('nodes', 'B', 0)
    doc['domains']['net']['drain'] = {'hard': 'exclude'}
    work_on(doc, ({'nodes': 'B'}, 'hard', 4))
    doc['maintenance']['w0']['windows'] = [{'start': 1, 'end': 5}]
    doc['questions']['time']['outages'] = [{'failures': 'gray', 'start': 0, 'end': 2}]
    row, _ = outcome(doc)
    assert (2, 'health_end') in [(e['instant'], e['kind']) for e in row.events]
    assert delivered(row, 'own') == [(0, 5, 0), (5, 8, 2)]


def test_a_timer_that_changes_nothing_does_not_prevent_convergence(monkeypatch):
    from netlab_sim._adapter import ModelNetwork

    ticks = []
    schedule = ModelNetwork.schedule

    def with_timer(self, sim, *args):
        def tick():
            ticks.append(sim.env.now)
            sim.at(sim.env.now + 0.25, tick)

        sim.at(sim.env.now + 0.25, tick)
        return schedule(self, sim, *args)

    monkeypatch.setattr(ModelNetwork, 'schedule', with_timer)
    doc = model_document(horizon=5)
    doc['questions']['time']['quiet_time'] = 1
    row, lost = outcome(doc)
    assert ticks == [0.25 * i for i in range(1, 20)]
    assert lost == 0
    assert (row.run['status'], row.convergence) == ('converged', {'stable_from': 0})


@pytest.mark.parametrize('unit,rate', [(1, 10), (2**-32, 2**-12)])
def test_a_loss_of_one_unit_of_the_resolution_is_a_loss(unit, rate):
    # The link carries one unit less than the demand offers. No tolerance hides it.
    doc = model_document(
        ('A-B',),
        horizon=10,
        fib=0,
        capacity=rate - unit,
        resolution=unit,
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': rate}},
    )
    row, lost = outcome(doc)
    assert lost == 10 * unit
    assert row.downtime[0]['duration'] == 10
    assert [item['loss'] for item in row.delivery] == [{'capacity': unit}]


def test_traffic_returns_when_a_last_resort_drain_ends():
    # The spare link carries 4 of 8 while the shorter one is a last resort.
    doc = model_document(
        ('A-B-main', 'A-B-spare'),
        horizon=30,
        fib=0,
        demands={'d': {'source': 'A', 'destination': 'B', 'rate': 8}},
    )
    doc['network']['links']['A-B-spare'].update(capacity=4, metric=2)
    doc['domains']['net']['drain'] = {'soft': 'last_resort'}
    row, lost = outcome(work_on(doc, ({'links': 'A-B-main'}, 'soft', 10)))
    assert delivered(row, 'd') == [(0, 10, 4), (10, 30, 8)]
    assert lost == 4 * 10


def test_delivery_spans_events_without_a_change_in_its_readings():
    result = quiet_outcome(
        outage_line('backup', 2, 8, 0), outputs=Outputs(delivery=True)
    )
    assert [event['instant'] for event in result.events] == [2, 8]
    (row,) = result.delivery
    assert row['interval'] == (0, 10)
    assert (row['offered'], row['delivered'], row['excused'], row['loss']) == (
        4,
        4,
        0,
        {},
    )
