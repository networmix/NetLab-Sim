# NetLab-Sim

## How much data is lost before forwarding recovers?

**2 Gbit lost, then back to 80 Gb/s.** In this model, DC1 sends 80 Gb/s to
DC2 over two independent, equal-cost paths. Each of the four links has
100 Gb/s of capacity. Equal-cost multipath (ECMP) sends 40 Gb/s over each path.

```text
        PoP1
       /    \
    DC1      DC2
       \    /
        PoP2
```

NetLab-Sim answers NetLab-Model's `loss_over_time` questions. It simulates
failure detection, route calculation and forwarding updates so you can
measure delivery during the transition.

| Time | What happens | Delivered to DC2 |
| --- | --- | ---: |
| Before the cut | Both paths carry traffic | 80 Gb/s |
| 0–50 ms | DC1 detects the cut to PoP1 immediately. The installed forwarding still sends half the traffic that way. | 40 Gb/s |
| 50–100 ms | The forwarding update sends all traffic via PoP2. | 80 Gb/s |

The lost volume is 40 Gb/s × 0.05 s = 2 Gbit. The surviving path has enough
capacity throughout. Full delivery resumes when forwarding changes.

## Answer a time question

In an empty directory, use Python 3.11 or later and install the model extra.

```bash
python -m pip install 'netlab-sim[model]'
```

Save this as `recovery.yaml`. The two paths have the same total routing
metric. The model disables local repair, which would let DC1 skip the
failed next hop before the forwarding update.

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

Save this as `recovery.py` and run `python recovery.py`. Case 0 is the
no-failure control. Case 1 applies the cut at time zero.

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

Each delivery row gives a rate for one interval. The loss is the total
shortfall over the 100 ms run. Sim records it in Gb/s × ms, so the script
divides by 1,000 to convert to Gbit.

To run the same question from the command line, use

```bash
netlab-sim run recovery.yaml --question recovery
```

The command writes `recovery.answers.json` in the current directory. In
the cut run, `loss[0].volume` is `2000` in Gb/s × ms,
`downtime[0].duration` is `50` ms of partial delivery, and
`peak.utilization` is `"4/5"`, or 80% of the surviving links' capacity.
Use `-r -` to write the answer to stdout. [Standalone command options](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#standalone-command)

## Explore from here

- **Test a shared duct.** If the first 3 km of both fibres share a duct,
  one excavation can cut both paths. Delivery falls to 0 Gb/s even if
  you upgrade all four links to 200 Gb/s. Routing the second fibre
  separately lets its path carry all 80 Gb/s after convergence.
  [Describe physical routes and failures with NetLab-Model](https://github.com/networmix/NetLab-Model/blob/v0.5.0/README.md)
- **Inspect forwarding before and after the update.** Pass
  `tables_at=(0, 60)` to `Outputs` to record the installed tables at those
  offsets in milliseconds. Replay a capture with NetGraph for a static
  traffic placement question.
  [Forwarding captures and replay](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#numbers-and-forwarding-captures) ·
  [NetGraph](https://github.com/networmix/NetGraph/blob/v0.30.0/README.md)
- **Run Open/R on every router.** With a Model version that reads Open/R, use
  `routing: open_r` alone or `routing: bgp, igp: open_r` to resolve BGP next
  hops over the routes each router has learned. Set a positive link delay.
  With either IGP, iBGP opens once both loopbacks have a path to each other.
  Both peers try to open each iBGP or eBGP session. The first successful
  attempt establishes one session for both peers, even on a tie.
  BGP follows the published route to a remote next hop.
  A directly connected external peer follows its own port even while an
  IGP calculation is pending. Local repair can redirect traffic before
  a remote route changes.
  Each neighbour detects an outage on its own timer and can move its
  Open/R session to a surviving parallel link independently. A restarting router
  sees a port that failed during the outage as down from the start.
  A port change alone starts no Open/R installation timer. With tunnels,
  Open/R advertises both loopbacks. The controller combines the newest
  publications from all enabled routers, including across a partition.
  [Open/R timers and example](docs/reference.md#openr-in-a-model)
- **Vary demand between runs.** Each run keeps its drawn offer across
  outages and recoveries. Forwarding captures use that same offer.
- **Account for failed endpoints.** A disabled sender or receiver excuses
  its traffic immediately, including demands carried by a tunnel mesh.
- **Track load, capacity and loss on a link.** Pass `loads=("DC1-PoP2",)` to
  `Outputs` for both directions of DC1–PoP2. Each run gives intervals for
  traffic carried, capacity available and loss by cause and priority.
  [Direction load series](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#direction-load-series)
- **Study outages and maintenance.** Measure how long a group is unhealthy,
  withdraw it after a delay and roll out phased work in recurring windows.
  A fault starting when work ends takes effect before the next admission.
  Shutdown events identify affected tunnels. Domain limits can cover
  several plans. A gate can check group health
  or ask a caller to test static questions throughout a proposed task,
  including cuts that matter only if another component fails.
  A start, a group withdrawal or a recovery can let a waiting task
  start at the same instant. Gates check a withdrawal even when the
  target drops traffic, since its neighbors may take the load.
  A live repair can clear the drop without waiting for traffic to
  recover first. A peak starting just as the network returns to
  normal cannot block the work.
  Schedule demand changes and check work against a separate forecast.
  Give a scheduled outage a `notice` period so the gate can plan around
  the cut and its repair. With `notice: 0` the repair becomes known
  when the outage starts. A task returned to the queue can restart
  preparation in time for that repair. The gate follows a withdrawal
  through its effects after repair. A timer that never changes the
  network cannot extend the check.
  Repeated offers can reuse a placement while the network stays unchanged.
  A campaign can install a version or replace link capacity in stages,
  pause on unhealthy targets and roll back. A reduction in capacity
  makes the gate check demand through the horizon. Running tasks keep
  their order during a pause. Work on a failed target can outlast an
  unannounced repair even with a zero-loss gate.
  [Demand over time](docs/reference.md#demand-over-time) ·
  [Campaigns](docs/reference.md#campaigns) ·
  [Maintenance and gates](docs/reference.md#maintenance-and-gates) ·
  [Run and build models from the command line](https://github.com/networmix/NetLab/blob/v0.12.0/README.md#run-and-build-models-from-the-command-line)

The public interface is `netlab_sim.frontend` (`run`, `Outputs`, `GateRequest`
and `ControllerRequest`) and `netlab-sim run`. The `model` extra requires
`netlab-model>=0.5.0,<0.6`. Sim runs time questions without NetGraph.
Time questions install every eligible equal-cost next hop, including
parallel links, unless a BGP domain sets `multipath: false`. Demands that NetLab-Model discards, such as a demand
from a node to itself, contribute no traffic or loss.
[Reference](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#model-time-questions)

## Development

From the repository root, set up the worktree and add the model extra to
run the time-question tests.

```bash
bash .superset/workspace.sh setup
venv/bin/python -m pip install -e '.[dev,model]'
make check-ci
```

`make check-ci` checks formatting, lint, types and tests with coverage.
`make qt` skips coverage, slow tests and benchmarks. CI covers Python 3.11
through 3.14 and free-threaded 3.14t.
[Installed wheel checks](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/reference.md#installed-wheel-checks) ·
[Roadmap](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/docs/roadmap.md)

## License

MIT
