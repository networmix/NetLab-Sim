# NetLab-Sim

NetLab-Sim simulates how an IP network behaves over time while it reacts to
failures and planned work. It reads a
[NetLab-Model](https://github.com/networmix/NetLab-Model/blob/v0.5.0/README.md)
file, follows failure detection, route calculation and the installation of new
forwarding tables, and reports how much traffic is lost along the way and when
the network settles again.

A static calculation shows whether the network can carry its traffic once
routing has converged. NetLab-Sim covers the time before that, when routers
still forward by tables that no longer match the network.

## Answer a time question

Data centre DC1 sends 80 Gb/s to DC2 over two equal-cost paths, each through its
own point of presence (PoP). Every link carries up to 100 Gb/s, and equal-cost
multipath routing puts 40 Gb/s on each path.

```text
        PoP1
       /    \
    DC1      DC2
       \    /
        PoP2
```

When the link between DC1 and PoP1 is cut, the path through PoP2 has room for all
80 Gb/s, but DC1 uses it only after installing a new forwarding table. In this
model the installation takes 50 ms, and until then half of the traffic is still
sent to the failed link.

Install the package with its `model` extra, which adds NetLab-Model. Python 3.11
or later is required.

```bash
python -m pip install 'netlab-sim[model]'
```

Save the model as `recovery.yaml`:

```yaml
units: {rate: Gb/s, time: ms, resolution: 1}
network:
  nodes: {DC1: {}, PoP1: {}, PoP2: {}, DC2: {}}
  links:
    DC1-PoP1: {ends: [DC1, PoP1], capacity: 100, metric: 1}
    DC1-PoP2: {ends: [DC1, PoP2], capacity: 100, metric: 1}
    PoP1-DC2: {ends: [PoP1, DC2], capacity: 100, metric: 1}
    PoP2-DC2: {ends: [PoP2, DC2], capacity: 100, metric: 1}
rules:
  - {nodes: '**', set: {detection_time: 0, fib_update_time: 50, local_repair: false}}
domains:
  net:
    nodes: '**'
    spf_delay: 0
    forwarding: {routing: shortest_paths, admission: none}
demands:
  sync: {source: DC1, destination: DC2, rate: 80}
failures:
  cut: {links: DC1-PoP1, effect: down}
questions:
  recovery: {type: loss_over_time, demands: sync, failures: [cut], horizon: 100}
```

The rule and the domain set the delays of the reaction. Routers notice a failed
port at once (`detection_time`), start calculating routes without delay (`spf_delay`)
and need 50 ms to install the result (`fib_update_time`). Local repair is off
because it would let DC1 stop using the failed port as soon as it notices the cut,
and nothing would be lost. The question `recovery` follows the network for 100 ms
after the cut.

Save this script as `recovery.py` and run `python recovery.py`:

```python
import netlab_model as nm
from netlab_sim.frontend import Outputs, run

model = nm.read_model("recovery.yaml")
request = nm.ask(model, "recovery")
result = run(request, outputs=Outputs(delivery=True))
(study,) = nm.attach(model, request, result).studies

for row in study.runs[1].delivery:
    start, end = row["interval"]
    print(f"{start}–{end} ms  {row['delivered']} Gb/s delivered")
print(f"{study.value('lost', 1) / 1000:g} Gbit lost")
```

```text
0–50 ms  40 Gb/s delivered
50–100 ms  80 Gb/s delivered
2 Gbit lost
```

Run 0 of the study is a control without the failure, and run 1 has the cut at time
zero. The loss is the missing rate multiplied by its duration, 40 Gb/s × 50 ms.
Since the model counts time in milliseconds, the script divides by 1,000 to print
gigabits.

The same question can be run from the command line:

```bash
netlab-sim run recovery.yaml --question recovery
```

This writes `recovery.answers.json` to the current directory. In its run with the
cut, `loss[0].volume` is `2000` (Gb/s × ms), `downtime[0].duration` is `50` because
delivery was incomplete for 50 ms, and `peak.utilization` is `"4/5"`, reached on the
path through PoP2 once it carries all the traffic. The
[command reference](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#standalone-command)
lists the other options.

## What it can simulate

Routers can run shortest-path routing or Open/R, or BGP with either of them inside
each AS, and every protocol has its own timers. Traffic can also take SR tunnels
that a central controller places and periodically recalculates. See
[Open/R](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#openr-in-a-model),
[BGP](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#bgp-in-a-model) and
[Tunnels and their controller](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#tunnels-and-their-controller).

During a run, elements can fail and return on a schedule or at random, and
[demand can change](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#demand-over-time)
with a daily profile or an uncertain forecast. Health policies watch groups of
elements and can take a group out of service when too few of its members work.

Maintenance plans take elements out of service, work on them inside recurring
windows and bring them back. Before a task starts, its gate can check the health of
a group or place the demand on the network as it will be during the work, and the
task waits if a limit would be broken. A campaign uses the same machinery to install
a version or change link capacity in stages, and can pause or roll back when the
changed elements become unhealthy. See
[Maintenance and gates](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#maintenance-and-gates) and
[Campaigns](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#campaigns).

Besides loss, a run can record
[the load, capacity and loss of chosen links](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#direction-load-series)
over time and
[the forwarding tables installed at chosen moments](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#numbers-and-forwarding-captures).
A recorded table can be replayed as a static placement question in
[NetGraph](https://github.com/networmix/NetGraph/blob/v0.30.0/README.md).

## Using it with the other packages

NetLab-Sim answers the `loss_over_time` questions of a model and needs only
NetLab-Model for that. It does not compute paths for a tunnel controller or answer
the static questions of a maintenance gate. A caller supplies those as Python
callbacks, and `netlab run` of
[NetLab](https://github.com/networmix/NetLab/blob/v0.12.0/README.md) comes with
both, built on NetGraph. The `netlab-sim` command has neither and refuses questions
that need them.

The public Python modules are `netlab_sim.frontend` for time questions and
`netlab_sim.bgp` for the BGP rules, which NetGraph uses to answer static questions.
The
[reference](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#model-time-questions)
describes them together with the exact rules of the simulation and its limits.

## Development

In a clone of the repository, create the virtual environment `venv`, add the
`model` extra for the tests of time questions, and run the checks:

```bash
bash .superset/workspace.sh setup
venv/bin/python -m pip install -e '.[dev,model]'
make check-ci
```

`make check-ci` checks formatting, lint and types and runs the tests with coverage.
For a quicker run, `make qt` leaves out coverage, slow tests and benchmarks. CI runs
the full checks on Python 3.11 to 3.14 and on the free-threaded build of 3.14.
Replaying recorded tables also needs NetGraph, as described under
[Installed wheel checks](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#installed-wheel-checks).
Planned work is listed in the
[roadmap](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/roadmap.md).

## License

[MIT](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/LICENSE)
