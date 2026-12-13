"""Throughput scenarios for the core loop and resources.

Run with ``pytest --benchmark-enable tests/test_benchmarks.py`` to get
timings; under the default ``--benchmark-disable`` each scenario runs once
as a smoke test.
"""

import pytest

from netlab_sim._core import Environment, Process, Timeout
from netlab_sim._exceptions import Interrupt
from netlab_sim._resources import Resource, Store

pytestmark = pytest.mark.benchmark


def _timeout_loop(n):
    env = Environment()

    def p(env):
        for _ in range(n):
            yield Timeout(env, 1)

    Process(env, p(env))
    env.run()
    return env.now


def _store_pingpong(n):
    env = Environment()
    st = Store(env, capacity=1)

    def prod(env):
        for i in range(n):
            yield st.put(i)

    def cons(env):
        for _ in range(n):
            yield st.get()

    Process(env, prod(env))
    Process(env, cons(env))
    env.run()
    return len(st.items)


def _resource_backlog(n):
    env = Environment()
    res = Resource(env, capacity=1)

    def u(env):
        with res.request() as r:
            yield r
            yield Timeout(env, 1)

    for _ in range(n):
        Process(env, u(env))
    env.run()
    return env.now


def _anyof_timeout(n):
    env = Environment()
    st = Store(env)

    def p(env):
        for _ in range(n):
            g = st.get()
            r = yield g | Timeout(env, 1)
            if g not in r:
                g.cancel()

    Process(env, p(env))
    env.run()
    return env.now


def _interrupts(n):
    env = Environment()

    def victim(env):
        while True:
            try:
                yield Timeout(env, 1000)
            except Interrupt:
                pass

    def attacker(env, v):
        for _ in range(n):
            yield Timeout(env, 1)
            v.interrupt()

    v = Process(env, victim(env))
    Process(env, attacker(env, v))
    env.run(until=n + 1)
    return env.now


def test_timeout_loop(benchmark):
    assert benchmark(_timeout_loop, 20_000) == 20_000


def test_store_pingpong(benchmark):
    assert benchmark(_store_pingpong, 10_000) == 0


def test_resource_backlog(benchmark):
    assert benchmark(_resource_backlog, 10_000) == 10_000


def test_anyof_timeout(benchmark):
    assert benchmark(_anyof_timeout, 10_000) == 10_000


def test_interrupts(benchmark):
    assert benchmark(_interrupts, 10_000) == 10_001


# ---------------------------------------------------------------------------
# Network layer
# ---------------------------------------------------------------------------


def _clos_converge(leaves, spines):
    from tests.model.clos import build_clos

    net = build_clos(leaves, spines)
    net.converge()
    return net.placement.delivered_total


def _clos_failure_cascade(leaves, spines):
    from netlab_sim._runtime import Simulation
    from tests.model.clos import build_clos

    net = build_clos(leaves, spines)
    env = Environment()
    sim = Simulation(env, net)
    links = list(net.links.values())
    for i, link in enumerate(links[:spines]):
        sim.at(10 + i, link.fail)
    sim.run_until(10 + spines + 1)
    return net.placement.delivered_total


def _lpm_lookups(n):
    import random

    from netlab_sim._model.lpm import PrefixTable

    rng = random.Random(1)
    t = PrefixTable(32)
    for _ in range(20_000):
        plen = rng.choice([8, 16, 24, 32])
        t.insert(rng.getrandbits(32) & (0xFFFFFFFF ^ ((1 << (32 - plen)) - 1)), plen, 1)
    f = t.freeze()
    hits = 0
    for _ in range(n):
        if f.lookup(rng.getrandbits(32)) is not None:
            hits += 1
    return hits


def test_clos8_converge(benchmark):
    assert benchmark(_clos_converge, 8, 4) > 0


def test_clos8_failure_cascade(benchmark):
    assert benchmark(_clos_failure_cascade, 8, 4) > 0


def test_lpm_lookups(benchmark):
    benchmark(_lpm_lookups, 20_000)


@pytest.mark.slow
@pytest.mark.timeout(300)
def test_clos64_converge(benchmark):
    assert benchmark(_clos_converge, 64, 8) > 0


@pytest.mark.parametrize('fixture', ['diamond', 'clos8x4', 'clos16x4'])
def test_study_windows(benchmark, fixture):
    """Explicit windows; baseline construction/convergence is outside timing."""
    if benchmark.disabled:
        pytest.skip('study qualification requires --benchmark-enable')
    from dataclasses import asdict

    from netlab_sim._runtime import FailureSet
    from netlab_sim._study import Study
    from tests.model.clos import build_clos
    from tests.runtime.test_study import diamond

    network = (
        diamond()[0]
        if fixture == 'diamond'
        else build_clos(8 if fixture == 'clos8x4' else 16, 4)
    )
    study = Study(network, keep={'events': 1, 'records': 1})
    draws = [
        FailureSet(excluded_links=(name,)) for name in sorted(network.state.links)[:4]
    ]
    benchmark.extra_info['workload'] = asdict(study.describe(duration=0.5))
    benchmark.extra_info['iterations_per_call'] = len(draws)
    result = benchmark(study.iterations, draws, horizon=0.25, quiet=0.125)
    assert all(
        row['data']['sim']['status'] == 'converged' for row in result.flow_results
    )


def test_benchmark_imports_resolve_in_this_tree():
    """The Sim and test imports named by the benchmark scripts resolve in this tree.

    For older packages, use each revision's own driver.
    """
    import ast
    import importlib
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    scripts = sorted((root / 'benchmarks').glob('*.py'))
    assert scripts
    for script in scripts:
        source = script.read_text()
        assert 'git show' not in source and "'show'" not in source, script.name
        assert "'archive'" not in source, script.name
        for node in ast.walk(ast.parse(source)):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module
                and (node.module.split('.')[0] in ('netlab_sim', 'tests'))
            ):
                module = importlib.import_module(node.module)
                for alias in node.names:
                    assert hasattr(module, alias.name) or importlib.import_module(
                        f'{node.module}.{alias.name}'
                    ), (script.name, node.module, alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split('.')[0] == 'netlab_sim':
                        importlib.import_module(alias.name)
