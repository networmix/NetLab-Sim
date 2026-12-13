"""S0 W1 scale benchmark; run sequentially on an otherwise idle machine.

    PYTHONHASHSEED=0 venv/bin/python -m benchmarks.s0_w1_scale

Compare revisions by running this script in each revision's own checkout.
The build is N devices, one IPv4 loopback each, N-1 unnumbered links, in one
batch. Tracing is off unless --tracemalloc is given. Consumer timings call the
helper on a synthetic index of headend names, not a full SRv6 commit.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import platform
import statistics
import sys
import time
import tracemalloc
from dataclasses import replace

from netlab_sim._model import network as nw
from netlab_sim._model import srv6


def emit(**fields):
    print(json.dumps(fields, sort_keys=True), flush=True)


def build(size: int, trace: bool):
    net = nw.Network(seed=1)
    devices = []
    gc.collect()
    if trace:
        tracemalloc.start()
    started, cpu_started = time.perf_counter(), time.process_time()
    with net.batch():
        for i in range(size):
            dev = net.add_device(f'd{i}')
            devices.append(dev)
            dev.add_loopback(
                'lo0', ipv4=[f'10.{(i >> 16) & 255}.{(i >> 8) & 255}.{i & 255}/32']
            )
        for i in range(size - 1):
            net.add_p2p(devices[i], 'e1', devices[i + 1], 'e0', unnumbered=True)
    elapsed, cpu = time.perf_counter() - started, time.process_time() - cpu_started
    retained = tracemalloc.get_traced_memory()[0] if trace else None
    if trace:
        tracemalloc.stop()
    # Exact ordered model records, including interfaces, epochs and allocators.
    # Excludes private validation bookkeeping that cannot affect model output.
    root = net.state
    fingerprint = hashlib.sha256(
        repr(
            (root.devices.sorted_items(), root.links.sorted_items(), root.allocators)
        ).encode()
    ).hexdigest()
    assert len(root.devices) == size and len(root.links) == size - 1
    emit(
        phase='build',
        devices=size,
        links=size - 1,
        seconds=elapsed,
        cpu_seconds=cpu,
        us_per_device=elapsed / size * 1e6,
        retained_bytes_per_device=retained / size if retained is not None else None,
        sha256=fingerprint,
    )


def consumers(count: int):
    net = nw.Network()
    net.add_device('spare')
    old = replace(net.state, srv6_consumers=frozenset(f'h{i}' for i in range(count)))
    dev = old.devices['spare']
    new = replace(
        old,
        devices=old.devices.set(
            'spare', replace(dev, config=replace(dev.config, enabled=False))
        ),
    )
    repeats = 10000 if count == 0 else 1000 if count <= 10000 else 100
    for _ in range(10):
        assert srv6.consumer_index(old, new) is old.srv6_consumers
    samples = []
    cpu_samples = []
    result = old.srv6_consumers
    for _ in range(7):
        gc.collect()
        gc.disable()
        start, cpu_start = time.perf_counter(), time.process_time()
        try:
            for _ in range(repeats):
                result = srv6.consumer_index(old, new)
        finally:
            samples.append((time.perf_counter() - start) / repeats * 1e6)
            cpu_samples.append((time.process_time() - cpu_start) / repeats * 1e6)
            gc.enable()
        assert result is old.srv6_consumers
    emit(
        phase='consumer_index',
        consumers=count,
        calls_per_sample=repeats,
        median_us=statistics.median(samples),
        median_cpu_us=statistics.median(cpu_samples),
        samples_us=samples,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tracemalloc', action='store_true')
    parser.add_argument('--sizes', type=int, nargs='+', default=[2000, 8000])
    parser.add_argument('--consumers', type=int, nargs='+', default=[0, 10000, 100000])
    args = parser.parse_args()
    emit(
        phase='environment',
        python=sys.version,
        platform=platform.platform(),
        processor=platform.processor(),
        hash_seed=os.environ.get('PYTHONHASHSEED'),
        tracemalloc=args.tracemalloc,
    )
    for size in args.sizes:
        build(size, args.tracemalloc)
    for count in args.consumers:
        consumers(count)


if __name__ == '__main__':
    main()
