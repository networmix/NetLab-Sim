# NetLab-Sim

[![CI](https://github.com/networmix/NetLab-Sim/actions/workflows/python-test.yml/badge.svg?branch=main)](https://github.com/networmix/NetLab-Sim/actions/workflows/python-test.yml)

NetLab-Sim answers NetLab-Model time questions. Given a `loss_over_time`
question, it simulates failures, outages and maintenance on one clock.
Routers detect failures, recompute routes and update forwarding. A run
measures traffic loss, downtime and peak utilization over the time it
covers. It reports whether forwarding settled and can record the installed
forwarding tables at chosen times.

Python 3.11+, including free-threaded builds.

## Install

```bash
pip install 'netlab-sim[model]'
```

Both the Python interface and the command need the `model` extra. It
requires `netlab-model>=0.3.0,<0.4`. NetLab-Sim imports as `netlab_sim`
and does not depend on NetGraph.

## Answer a time question

Save this model as `diamond.yaml`. Traffic from A to D splits equally over
two paths. The question compares normal operation with a failure of B–D
at time zero. Routers detect the failure immediately and take 50 ms to
install the new forwarding tables.

```yaml
units: {time: ms, resolution: 1}
network:
  nodes:
    A: {detection_time: 0, fib_update_time: 50}
    B: {detection_time: 0, fib_update_time: 50}
    C: {detection_time: 0, fib_update_time: 50}
    D: {detection_time: 0, fib_update_time: 50}
  links:
    A-B: {ends: [A, B], capacity: 11, metric: 1}
    A-C: {ends: [A, C], capacity: 11, metric: 1}
    B-D: {ends: [B, D], capacity: 11, metric: 1}
    C-D: {ends: [C, D], capacity: 11, metric: 1}
domains:
  net:
    nodes: "**"
    spf_delay: 0
    forwarding: {routing: shortest_paths, admission: none}
demands:
  d: {source: A, destination: D, rate: 10}
failures:
  cut: {links: B-D, effect: down}
questions:
  loss: {type: loss_over_time, demands: "**", horizon: 100, failures: [cut]}
```

Run the question in Python. Case 0 is the control and case 1 is the cut.

```python
import netlab_model as nm
from netlab_sim.frontend import Outputs, run

model = nm.read_model("diamond.yaml")
request = nm.ask(model, "loss")
result = run(request, outputs=Outputs(delivery=True, tables_at=(0, 60)))
answer = nm.attach(model, request, result)
(study,) = answer.studies
print(study.value("lost", 1), study.value("downtime", 1), study.value("peak", 1))
```

The output is `250 (50,) 10/11`. The cut loses 5 Gb/s for 50 ms, or
250 Gb/s × ms (0.25 Gb). The tuple gives downtime per demand
in milliseconds. After the update, the surviving path carries 10 of
its 11 Gb/s.

`run` returns NetLab-Model's `Result` with one `TimeStudy` per study and a
`TimeRunResult` per run. `Outputs` selects the optional delivery rows and
the offsets at which to record installed forwarding. A maintenance plan with
a gate takes a callback, `run(request, gate=...)`, that receives a
`GateRequest`.

To write the answer to `diamond.answers.json` in the current directory, run

```bash
netlab-sim run diamond.yaml --question loss
```

Use `-r FILE` for another path, `-r -` for stdout or `--no-results` to run
without an answers document. For gated or static questions, install
`netlab[sim]` and use [NetLab](https://github.com/networmix/NetLab/blob/v0.8.0/README.md#run-and-build-models-from-the-command-line),
for example `netlab run diamond.yaml --output-dir out`.

See [model time questions](https://github.com/networmix/NetLab-Sim/blob/v0.2.0/docs/reference.md#model-time-questions) for the
result tables, stop statuses, recorded tables and replay, maintenance and
the command.

## Public interface

The public interface consists of `netlab_sim.frontend` (`run`, `Outputs` and
`GateRequest`) and the `netlab-sim run` command. Modules whose names start
with an underscore are internal and may change without notice.

## Development

From the repository root, use a separate environment for each checkout.

```bash
bash .superset/workspace.sh setup
venv/bin/python -m pip install -e '.[dev,model]'
make check-ci
make qt
```

Setup installs the development tools. The second command adds NetLab-Model
so the time-question tests run. `make check-ci` checks formatting, lint,
types and tests with coverage. `make qt` skips coverage, slow tests and
benchmarks. See the [installed wheel checks](https://github.com/networmix/NetLab-Sim/blob/v0.2.0/docs/reference.md#installed-wheel-checks)
for recorded-table replay.

CI runs the development checks on Python 3.11 to 3.14 and free-threaded
3.14t. For the planned work and its status, see the
[roadmap](https://github.com/networmix/NetLab-Sim/blob/v0.2.0/docs/roadmap.md).

## License

MIT
