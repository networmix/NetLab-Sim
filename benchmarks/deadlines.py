"""Manual deadline benchmark on the working tree.

Compare revisions by running this script in each revision's own checkout
with the same Python executable, old/new/old. Add ``--carrier --repeats 1``
to run the carrier-debounce workload (which also measures derivations,
commits and delta dispatch). Construction and initial convergence are untimed.
Link handles are captured once, before timing.
--deadline-only excludes the initial failures and zero-delay work from timing.
"""

import argparse
import dataclasses
import hashlib
import json
import statistics
import sys
import time

from netlab_sim._base import rounds
from netlab_sim._base.core import Environment
from netlab_sim._model.lpm import FrozenPrefixTable
from netlab_sim._model.network import Network
from netlab_sim._model.state import FloatArray, PMap
from netlab_sim._runtime import simulation


def freeze(value):
    """Stable values, including prefix tables whose default repr includes an address."""
    if dataclasses.is_dataclass(value):
        return (
            type(value).__name__,
            tuple(
                (f.name, freeze(getattr(value, f.name)))
                for f in dataclasses.fields(value)
                if f.name
                not in ('l3_interfaces', 'interface_index')  # internal indexes
            ),
        )
    if isinstance(value, PMap):
        return tuple(
            (freeze(k), freeze(v))
            for k, v in sorted(value.items(), key=lambda kv: repr(kv[0]))
        )
    if isinstance(value, FrozenPrefixTable):
        return freeze(value.items())
    if isinstance(value, (list, tuple, FloatArray)):
        return tuple(freeze(v) for v in value)
    if isinstance(value, frozenset):
        return tuple(sorted((freeze(v) for v in value), key=repr))
    assert isinstance(value, (str, int, float, bytes, bool, type(None))), type(value)
    return value


def isolated(n):
    env = Environment()
    net = Network()
    calls = 0

    def run(state, now, entities):
        nonlocal calls
        calls += len(entities)
        return state

    kind = rounds.Kind(0, rounds.DEBOUNCE, run, lambda d, s: set())
    pipe = rounds.Pipeline(env, net, [kind])
    for i in range(n):
        pipe.schedule_entity(kind, i, i + 1, 0)
    start = time.perf_counter()
    env.run()
    elapsed = time.perf_counter() - start
    assert calls == n and not kind.pending
    assert not pipe.scheduled and not pipe.round_end_scheduled
    return elapsed, {'calls': calls}


def carrier(n, *, deadline_only=False):
    net = Network()
    a, b = net.add_device('A'), net.add_device('B')
    a.add_loopback('lo', ipv4=['10.0.0.1/32'])
    b.add_loopback('lo', ipv4=['10.0.0.2/32'])
    for i in range(n):
        net.add_p2p(a, f'e{i}', b, f'e{i}', speed=1e9, unnumbered=True)
        a.interface(f'e{i}').configure(carrier_delay_down=0.001 * (i + 1))
    env = Environment()
    sim = simulation.Simulation(env, net, extract_events=False)
    links = [net.link(name) for name in sorted(net.state.links)]

    def fail_all():
        for link in links:
            link.fail()

    sim.at(1, fail_all)
    deadline_start = []
    sim.at(1.001, lambda: deadline_start.append(time.perf_counter()))
    if deadline_only:
        sim.run_until(1)
    start = time.perf_counter()
    sim.run_until(1 + 0.001 * (n + 2))
    end = time.perf_counter()
    elapsed = end - start
    # Include the full final tree and round/origin history, not just run counts.
    evidence = repr(freeze((net.state, sim.timeline.records))).encode()
    return elapsed, {
        'records': len(sim.timeline.records),
        'fingerprint': hashlib.sha256(evidence).hexdigest(),
        'deadline_seconds': end - deadline_start[0],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--carrier', action='store_true')
    parser.add_argument('--deadline-only', action='store_true')
    parser.add_argument('--repeats', type=int, default=7)
    parser.add_argument(
        '--sizes', type=int, nargs='+', default=[250, 500, 1000, 2000, 4000]
    )
    args = parser.parse_args()
    print(
        json.dumps(
            {
                'python': sys.version,
                'workload': 'carrier' if args.carrier else 'isolated',
                'deadline_only': args.deadline_only,
            }
        ),
        flush=True,
    )

    def measure(n):
        return (
            carrier(n, deadline_only=args.deadline_only)
            if args.carrier
            else isolated(n)
        )

    if not args.carrier:
        for _ in range(3):
            isolated(1000)
    for n in args.sizes:
        samples = []
        deadline_samples = []
        evidence = {}
        for _ in range(args.repeats):
            elapsed, result = measure(n)
            if 'deadline_seconds' in result:
                deadline_samples.append(result.pop('deadline_seconds'))
            if evidence:
                assert evidence == result
            evidence = result
            samples.append(elapsed)
        median = statistics.median(samples)
        print(
            json.dumps(
                {
                    'n': n,
                    'seconds': samples,
                    'median_seconds': median,
                    'us_per_deadline': median / n * 1e6,
                    'deadline_seconds': deadline_samples,
                    **evidence,
                }
            ),
            flush=True,
        )


if __name__ == '__main__':
    main()
