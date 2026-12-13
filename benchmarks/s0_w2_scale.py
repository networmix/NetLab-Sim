"""Fresh-process LPM latency and 2,000-device convergence memory.

Run from the repository root with its venv interpreter:
  python -m benchmarks.s0_w2_scale --output /tmp/s0-w2.json
Each case runs in its own process on this checkout. Compare revisions by
running this script in each revision's own checkout, old/new/old. Run only
after other benchmarks/checks have finished. The process snapshots in the
JSON are evidence to inspect, not an automatic guarantee of a quiet host.
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import random
import statistics
import subprocess
import sys
import time
from pathlib import Path


def lookup():
    from netlab_sim._model.lpm import PrefixTable

    results = {}
    for bits in (32, 128):
        for shape in ('host', 'mixed', 'miss'):
            rng = random.Random(314159 + bits)
            lengths = (
                [bits]
                if shape == 'host'
                else ([8, 16, 24, 32] if bits == 32 else [32, 48, 64, 128])
            )
            builder = PrefixTable(bits)
            entries = []
            for _ in range(1024):
                plen = rng.choice(lengths)
                shift = bits - plen
                # Only the lower half of the address space is populated.
                net = (rng.getrandbits(bits - 1) >> shift) << shift
                builder.insert(net, plen, 1)
                entries.append((net, shift))
            if shape == 'mixed':
                builder.insert(0, 0, 1)
            table = builder.freeze()
            addresses = []
            for index in range(1024):
                net, shift = entries[index]
                address = net | rng.getrandbits(shift)
                if shape == 'miss' or (shape == 'mixed' and index % 2):
                    address = rng.getrandbits(bits - 1) | (1 << (bits - 1))
                addresses.append(address)
            for method in ('lookup', 'lookup_iter'):
                call = getattr(table, method)

                def batch(call=call, addresses=addresses, method=method):
                    hits = 0
                    for _ in range(128):
                        for address in addresses:
                            if method == 'lookup':
                                hits += call(address) is not None
                            else:
                                hits += len(tuple(call(address)))
                    return hits

                batch()  # adaptive interpreter/cache warmup, outside samples
                samples = []
                hits = 0
                gc.disable()
                try:
                    for _ in range(9):
                        start = time.perf_counter_ns()
                        hits = batch()
                        samples.append((time.perf_counter_ns() - start) / 131072)
                finally:
                    gc.enable()
                results[f'ipv{4 if bits == 32 else 6}/{shape}/{method}'] = {
                    'median_ns': statistics.median(samples),
                    'samples_ns': samples,
                    'matches': hits,
                    'prefixes': len(table),
                    'lengths': table.lengths(),
                }
    return results


def converge():
    import tracemalloc

    from netlab_sim._model.network import Network

    count = 2000
    net = Network(seed=1)
    devices = []
    with net.batch():
        for index in range(count):
            dev = net.add_device(f'd{index}')
            devices.append(dev)
            dev.add_loopback('lo0', ipv4=[f'10.0.{index >> 8}.{index & 255}/32'])
        for index in range(count - 1):
            net.add_p2p(devices[index], 'e1', devices[index + 1], 'e0', unnumbered=True)
    gc.collect()
    tracemalloc.start(25)
    before = tracemalloc.take_snapshot()
    net.converge()
    after = tracemalloc.take_snapshot()
    tracemalloc.stop()
    diff = after.compare_to(before, 'lineno')
    retained = sum(item.size_diff for item in diff)
    device = net.state.devices['d5']
    return {
        'devices': count,
        'retained_bytes': retained,
        'bytes_per_device': retained / count,
        'top_allocations': [str(item) for item in diff[:14]],
        'ribs': {int(af): len(rib) for af, rib in device.ribs.items()},
        'fibs': {int(af): len(fib.entries) for af, fib in device.fibs.items()},
    }


def processes():
    rows = subprocess.check_output(
        ['ps', '-Ao', 'pid,pcpu,etime,comm'], text=True
    ).splitlines()
    return sorted(rows[1:], key=lambda row: float(row.split()[1]), reverse=True)[:12]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    parser.add_argument(
        '--cases',
        nargs='+',
        choices=('lookup', 'converge'),
        default=('lookup', 'converge'),
    )
    parser.add_argument('--case', choices=('lookup', 'converge'))
    args = parser.parse_args()
    if args.case:
        data = lookup() if args.case == 'lookup' else converge()
        import netlab_sim

        print(json.dumps({'source': netlab_sim.__file__, 'data': data}))
        return
    assert args.output is not None, '--output is required'
    repo = Path(__file__).resolve().parents[1]
    result: dict[str, object] = {'python': sys.version}
    runs = []
    result['runs'] = runs
    for case in args.cases:
        print(case, flush=True)
        before = processes()
        uptime_before = subprocess.check_output(['uptime'], text=True).strip()
        data = subprocess.check_output(
            [sys.executable, '-m', 'benchmarks.s0_w2_scale', '--case', case],
            cwd=repo,
            env={**os.environ, 'PYTHONHASHSEED': '0'},
            text=True,
        )
        runs.append(
            {
                'case': case,
                'uptime_before': uptime_before,
                'uptime_after': subprocess.check_output(['uptime'], text=True).strip(),
                'processes_before': before,
                'processes_after': processes(),
                **json.loads(data),
            }
        )
        args.output.write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
