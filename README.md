# NetLab-Sim

[![CI](https://github.com/networmix/NetLab-Sim/actions/workflows/python-test.yml/badge.svg?branch=main)](https://github.com/networmix/NetLab-Sim/actions/workflows/python-test.yml)

NetLab-Sim answers NetLab-Model time questions. Given a `loss_over_time`
question about a network written in a NetLab-Model document, it runs the
network through failures, outages and maintenance on one clock: routers
detect a failure, recompute routes and reprogram forwarding, and traffic is
lost until they do. Each run reports loss, downtime, peak utilization and
convergence, and can record the installed forwarding at chosen offsets.

Python 3.11+, including free-threaded builds.

## Install

```bash
pip install "netlab-sim[model] @ git+https://github.com/networmix/NetLab-Sim"
```

The `model` extra requires `netlab-model>=0.3.0.dev1,<0.4`. NetLab-Sim
imports as `netlab_sim` and does not depend on NetGraph.

## Answer a time question

```python
import netlab_model as nm
from netlab_sim.frontend import Outputs, run

model = nm.read_model("diamond.yaml")
request = nm.ask(model, "loss")
result = run(request, outputs=Outputs(delivery=True, tables_at=(0, 0.06)))
answer = nm.attach(model, request, result)
(study,) = answer.studies
print(study.value("lost", 1), study.value("downtime", 1), study.value("peak", 1))
```

`run` returns NetLab-Model's `Result`: one `TimeStudy` per study, with a
`TimeRunResult` per run. `Outputs` selects the optional delivery rows and
the offsets at which to record installed forwarding. A maintenance plan with
a gate takes a callback, `run(request, gate=...)`, that receives a
`GateRequest`.

From the command line, `netlab-sim run MODEL --question NAME` writes the
selected answers to `<model_stem>.answers.json` in the current directory.
Use `-r FILE` for another path, `-r -` for stdout or `--no-results` to run
without an answers document. Use `netlab run` for a model with gated or
static questions.

See [model time questions](docs/reference.md#model-time-questions) for the
result tables, stop statuses, recorded tables and replay, maintenance and
the command.

## Public interface

The public interface is `netlab_sim.frontend` (`run`, `Outputs` and
`GateRequest`) and the `netlab-sim run` command. Modules whose names start
with an underscore are the implementation: a discrete-event engine, a
network model with RIBs, FIBs, ECMP, LAGs and SRv6, its binding to the
clock, protocol agents and a native failure study. They have no
compatibility promise. A standalone programmable simulator is a possible
later scope in the [roadmap](docs/roadmap.md).

## Development

```bash
make dev          # venv, dependencies, pre-commit hooks
make check-ci     # lint, types, tests with coverage
make qt           # quick tests
make venv-ft      # free-threaded venv (python3.14t)
make check-ft     # the same checks without the GIL
```

CI runs Python 3.11 to 3.14 and the free-threaded 3.14t build. Reports on
each development slice, with their evidence and measurements, are in
[docs/history](docs/history/README.md).

Planned work is ordered in the roadmap, [docs/roadmap.md](docs/roadmap.md).
Its contracts are in [docs/design](docs/design/README.md); they describe
future behaviour, not features available today.

## License

MIT
