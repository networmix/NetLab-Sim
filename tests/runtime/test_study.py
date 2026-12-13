import json
import subprocess
import sys
from fractions import Fraction

import pytest

from netlab_sim import _core as core
from netlab_sim._runtime import Draws, FailureSet, FaultEvent, Process, Schedule
from netlab_sim._study import Study
from tests.model.test_network import build_diamond


def diamond(**kwargs):
    net, devices = build_diamond(**kwargs)
    net.add_demand('d', 'R1', '10.0.0.4', 100e6)
    return net, devices


def test_iterations_equal_direct_convergence_and_preserve_baseline():
    net, _ = diamond()
    study = Study(net)
    root = net.state
    draws = list(Draws.enumerate(net)) + list(Draws.enumerate(net, 'devices'))
    result = study.iterations(Draws(draws + draws))
    assert net.state is root
    assert len(result.flow_results) == 9
    for draw, record in zip(draws, result.flow_results, strict=False):
        fork = study.network.fork()
        for name in draw.excluded_nodes:
            fork.device(name).configure(enabled=False)
        for name in draw.excluded_links:
            fork.link(name).fail()
        fork.converge()
        assert record['summary']['total_delivered'] == fork.placement.delivered_total
        assert record['failure_id'] == draw.failure_id
        assert record['occurrence_count'] == 2
    assert result.metadata['iterations'] == 18
    assert result.baseline['summary']['total_delivered'] == 100e6
    assert all(r['occurrence_count'] == 2 for r in result.rows())
    exported = result.to_dict()
    json.dumps(exported, allow_nan=False)
    exported['data']['flow_results'].clear()
    assert len(result.flow_results) == 9


def test_exact_transient_loss_with_fib_update_time():
    net, _ = diamond(fib_update_time=0.05)
    result = Study(net).iterations(
        [FailureSet(excluded_links=('R1:eth1--R2:eth1',))], horizon=0.25
    )
    row = result.flow_results[0]
    extras = row['data']['sim']
    assert row['summary']['total_delivered'] == 100e6
    assert extras['status'] == 'converged'
    assert extras['convergence_time'] == pytest.approx(0.05)
    assert extras['transient_loss'] == pytest.approx(50e6 * 0.05)
    assert extras['per_demand']['d']['downtime'] == pytest.approx(0.05)
    assert extras['loss_integral'] == pytest.approx(50e6 * 0.05)
    assert extras['event_counts']['LinkStateEvent'] == 2
    assert extras['observed_drop_reasons']


def test_process_integral_availability_and_concurrent_union():
    net, _ = diamond()
    events = Schedule(
        [
            FaultEvent((('device', 'R1'),), 1, 3),
            FaultEvent((('device', 'R1'),), 2, 1),
            FaultEvent((('device', 'R4'),), 3, 2),
        ]
    )
    result = Study(net).process(events, 6)
    metrics = result.sim
    # The failed endpoints excuse the demand throughout [1,5), including overlap.
    assert metrics['per_demand']['d']['downtime'] == 0
    assert metrics['per_demand']['d']['unavailability'] == 0
    assert metrics['loss_integral'] == 0
    assert metrics['concurrent_failure_histogram'] == {'0': 2, '1': 3, '2': 1}
    assert result.flow_results[0]['summary']['total_delivered'] == 100e6
    assert metrics['fault_events'] == 3
    json.dumps(result.to_dict(), allow_nan=False)


def test_process_horizon_does_not_run_future_repairs():
    net, _ = diamond()
    result = Study(net).process(
        Schedule(
            [
                FaultEvent((('device', 'R1'),), 1, 100),
                FaultEvent((('device', 'R4'),), 4, 1),
            ]
        ),
        3,
    )
    assert result.sim['fault_events'] == 1
    # The source is still failed at the horizon, but it excuses the offer.
    assert result.sim['per_demand']['d']['downtime'] == 0
    assert result.flow_results[0]['failure_state']['excluded_nodes'] == ['R1']
    assert result.flow_results[0]['summary']['total_delivered'] == 0


def test_enumerate_explicit_case_retention_and_empty_cases():
    net, _ = diamond()
    study = Study(
        net, keep={'arrays': True, 'timeline': True, 'reports': True, 'roots': 1}
    )
    result = study.iterations(
        Draws.enumerate(study.network, 'devices', risk_groups=study.risk_groups),
        restore=False,
    )
    assert len(result.flow_results) == 4
    assert all(
        row['data']['sim']['recovery_convergence_time'] is None
        for row in result.flow_results
    )
    assert result.flow_results[0]['data']['sim']['utilization_series']
    assert result.flow_results[0]['data']['sim']['timeline']
    explicit = study.iterations([FailureSet(excluded_nodes=('R1',))], restore=False)
    assert explicit.flow_results == result.flow_results[:1]
    assert study.iterations([]).flow_results == []
    assert study.process(Process({}), 1).sim['per_demand']['d']['unavailability'] == 0
    empty = Study(
        __import__('netlab_sim._model.network', fromlist=['Network']).Network()
    )
    assert (
        empty.iterations([FailureSet()]).flow_results[0]['summary']['overall_ratio']
        == 1
    )


@pytest.mark.parametrize(
    'options', [{'parallelism': 2}, {'t0': -1}, {'horizon': float('nan')}]
)
def test_invalid_iteration_options(options):
    net, _ = diamond()
    with pytest.raises(ValueError):
        Study(net).iterations([], **options)


def test_invalid_keep_and_process_horizon():
    net, _ = diamond()
    with pytest.raises(ValueError, match='keep'):
        Study(net, keep={'bad': 1})
    with pytest.raises(ValueError, match='horizon'):
        Study(net).process(Process({}), 0)


def test_core_import_and_native_study_without_site_packages():
    result = subprocess.run(
        [
            sys.executable,
            '-S',
            '-c',
            'import sys; from netlab_sim._study import Study; '
            'from netlab_sim._runtime import Process; '
            'assert not any(m == "ngraph" or m.startswith("ngraph.") for m in sys.modules)',
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_cli_module_import_does_not_run_the_command():
    result = subprocess.run(
        [sys.executable, '-c', "import netlab_sim.__main__; print('import returned')"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert (result.returncode, result.stdout, result.stderr) == (
        0,
        'import returned\n',
        '',
    )


def test_cli_missing_optional_dependency():
    result = subprocess.run(
        [sys.executable, '-S', '-m', 'netlab_sim', 'run', 'unused.yaml'],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert result.stdout == ''
    assert 'install netlab-sim[model] to run a model' in result.stderr


def two_rate_network(rates=(15, 7), *, q=1, capacity=1e9):
    from netlab_sim._model.network import Network

    net = Network(q=q)
    with net.batch():
        a, b = net.add_device('a'), net.add_device('b')
        a.add_loopback('lo', ipv4=['10.0.0.1/32'])
        b.add_loopback('lo', ipv4=['10.0.0.2/32'])
        net.add_p2p(a, 'e', b, 'e', unnumbered=True, speed=capacity)
        a.add_route('10.0.0.2/32', ['e'])
        for i, rate in enumerate(rates):
            net.add_demand(f'd{i:04}', 'a', '10.0.0.2', rate)
    return net


def test_healthy_roundoff_is_not_loss_or_downtime():
    study = Study(two_rate_network())
    # The two claims are counted in whole units, so the healthy 15 bit/s is exact.
    assert study.network.placement.demands['d0000'].delivered == 15
    result = study.process(Process({}), 10)
    for row in [result.baseline, *result.flow_results]:
        assert row['summary']['lossy_flows'] == 0
        assert row['summary']['overall_ratio'] == 1
        assert all(flow['lost'] == 0 for flow in row['flows'])
        assert all(flow['delivered'] == flow['offered'] for flow in row['flows'])
    assert result.sim['loss_integral'] == 0
    assert all(
        metric == {'downtime': 0, 'unavailability': 0, 'loss_integral': 0}
        for metric in result.sim['per_demand'].values()
    )


@pytest.mark.parametrize('size', [100, 1000])
def test_metrics_visit_delivery_tuples_linearly(size):
    from dataclasses import replace

    from netlab_sim._core import Environment
    from netlab_sim._runtime import Simulation
    from netlab_sim._runtime.timeline import PlacementEvent

    class Visits:
        def __init__(self, pairs):
            self.pairs = pairs
            self.count = 0

        def __iter__(self):
            for pair in self.pairs:
                self.count += 1
                yield pair

    study = Study(two_rate_network([1] * size))
    sim = Simulation(Environment(), study.network.fork())
    registry = sim.failures(Schedule([]))
    samples = []
    for i, event in enumerate(sim.timeline.events):
        if isinstance(event, PlacementEvent):
            pairs = Visits(event.demand_offered)
            samples.append(pairs)
            sim.timeline.events[i] = replace(event, demand_offered=pairs)
    metrics = study._metrics(sim, registry, 0, 10)
    assert len(metrics['per_demand']) == size
    assert sum(sample.count for sample in samples) <= 3 * size * len(samples)


@pytest.mark.parametrize('keys', [('events', 'records')])
def test_study_history_budgets_preserve_full_run_metrics(keys):
    net = two_rate_network()
    # Cut the transmission, not an endpoint, to retain a measured 40 s shortfall.
    events = Schedule(
        [FaultEvent((('link', 'a:e--b:e'),), 1 + i * 2, 1) for i in range(40)]
    )
    full = Study(net).process(events, 82)
    bounded = Study(net, keep=dict.fromkeys(keys, 0))
    sim = bounded._simulation()
    assert sim.timeline.keep_events == sim.timeline.keep_records == 0
    result = bounded.process(events, 82)
    assert result.sim['per_demand'] == full.sim['per_demand']
    assert result.sim['loss_integral'] == full.sim['loss_integral']
    assert result.sim['per_demand']['d0000']['downtime'] == 40
    assert result.sim['commits'] == full.sim['commits']
    assert result.sim['dropped_events'] > 0
    assert result.sim['dropped_records'] > 0


def test_bounded_records_preserve_convergence_time():
    net, _ = diamond(fib_update_time=0.05)
    draws = [FailureSet(excluded_nodes=('R1', 'R2', 'R3', 'R4'))]
    full = Study(net).iterations(draws)
    bounded = Study(net, keep={'events': 0, 'records': 0}).iterations(draws)
    assert (
        bounded.flow_results[0]['data']['sim']['convergence_time']
        == full.flow_results[0]['data']['sim']['convergence_time']
    )
    assert (
        bounded.flow_results[0]['data']['sim']['transient_loss']
        == full.flow_results[0]['data']['sim']['transient_loss']
    )


@pytest.mark.parametrize(
    'rate,q', [(10**12, 1), (Fraction(1, 2**13), Fraction(1, 2**53))]
)
def test_same_one_quantum_loss_for_exports_and_integrals(rate, q):
    # A recorded quantum is real loss even below a floating-point tolerance.
    # Both rates are exact binary multiples of q: the offer is rate / q units
    # and the capacity one unit fewer.
    net = two_rate_network([float(rate)], q=q, capacity=float(rate - q))
    study = Study(net)
    result = study.process(Process({}), 10)
    flow = result.baseline['flows'][0]
    metrics = result.sim['per_demand']['d0000']
    assert result.baseline['summary']['lossy_flows'] == 1
    assert flow['lost'] == pytest.approx(float(q), rel=1e-9, abs=0)
    assert metrics['loss_integral'] == pytest.approx(float(q) * 10, rel=1e-9, abs=0)
    assert metrics['downtime'] == 10
    assert metrics['unavailability'] == 1


def test_integrals_timestamp_coalescing_missing_demand_and_window_edges():
    from netlab_sim._study import _DeliveryIntegrals

    names = ('large', 'small')
    integral = _DeliveryIntegrals(names, 1)
    integral.sample(0, names, ())
    integral.sample(2, names, [('small', 1)])
    integral.sample(2, names, [('small', 0.5)])
    integral.sample(4, names, ())
    metrics = integral.metrics(5)
    assert metrics['large']['loss_integral'] == 0
    assert metrics['small'] == {
        'loss_integral': 1,
        'downtime': 2,
        'unavailability': 0.5,
    }
    assert integral.metrics(5) == metrics  # Reporting does not advance/mutate it.


@pytest.mark.parametrize('key', ['keep_events', 'keep_records'])
def test_retention_keys_have_no_aliases(key):
    with pytest.raises(ValueError, match='unknown keep options'):
        Study(two_rate_network(), keep={key: 1})


def test_iterations_end_at_the_observation_window_despite_recurring_timers():
    """A periodic timer (a protocol hello) never empties the heap; the
    iteration must stop at t0 + horizon, not drain the queue."""
    from netlab_sim._model.network import Network
    from netlab_sim._runtime.failures import FailureSet
    from netlab_sim._study import Study

    net = Network()
    net.add_device('R')
    study = Study(net)
    create = study._simulation
    ticks = []

    def with_timer(start=0):
        sim = create(start)

        def heartbeat():
            while True:
                yield core.Timeout(sim.env, 1)
                ticks.append(sim.env.now)

        core.Process(sim.env, heartbeat())
        return sim

    study._simulation = with_timer
    result = study.iterations([FailureSet()], t0=1, horizon=1, restore=False)
    assert result is not None
    assert ticks and max(ticks) <= 2.0


def test_failure_patterns_keep_names_with_commas_apart():
    # One device named 'a,b' is not the pair of devices 'a' and 'b'.
    net = two_rate_network((3,), capacity=3)
    net.add_device('a,b')
    net.converge()
    one, pair = FailureSet(('a,b',)), FailureSet(('a', 'b'))
    assert one.failure_id != pair.failure_id
    for draws in ([one, pair], [pair, one]):
        rows = Study(net).iterations(draws).flow_results
        assert sorted(
            (
                row['failure_state']['excluded_nodes'],
                row['occurrence_count'],
                row['summary']['total_delivered'],
            )
            for row in rows
        ) == [(['a', 'b'], 1, 0.0), (['a,b'], 1, 3.0)]
    (row,) = Study(net).iterations([one, one]).flow_results
    assert (row['failure_state']['excluded_nodes'], row['occurrence_count']) == (
        ['a,b'],
        2,
    )


@pytest.mark.parametrize('field', ['excluded_nodes', 'excluded_links', 'risk_groups'])
@pytest.mark.parametrize(
    'values', ['ab', iter(['ab']), None, {'ab'}, ['ab', 1]], ids=repr
)
def test_failure_set_takes_a_sequence_of_names_only(field, values):
    with pytest.raises(ValueError, match=f'^{field}: expected a sequence of name'):
        FailureSet(**{field: values})
    assert getattr(FailureSet(**{field: ['ab']}), field) == ('ab',)


def test_a_failed_device_is_kept_in_the_case_it_fails():
    # Before the check an iterator was spent by validation and the case ran healthy.
    net = two_rate_network((5,), capacity=3)
    (row,) = Study(net).iterations([FailureSet(excluded_nodes=['a'])]).flow_results
    assert row['failure_state']['excluded_nodes'] == ['a']
    assert (row['summary']['total_offered'], row['summary']['total_delivered']) == (
        0.0,
        0.0,
    )


def test_study_names_carry_no_units_and_no_placeholders():
    result = Study(two_rate_network((3,), capacity=2)).process(Process({}), 1)
    document = json.dumps(result.to_dict())
    for word in ('bits', 'seconds', 'bytes', '_unit', 'cost_distribution'):
        assert word not in document
    # The units are declared once, in one map.
    assert result.to_dict()['units'] == {'rate': 'bit/s', 'volume': 'bit', 'time': 's'}
    (flow,) = result.baseline['flows']
    assert (flow['offered'], flow['delivered'], flow['lost']) == (3, 2, 1)
    assert 'failure_trace' not in result.baseline
    assert result.baseline['summary']['lossy_flows'] == 1
