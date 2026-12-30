# Reference

This page describes how NetLab-Sim answers the time questions of a
[NetLab-Model](https://github.com/networmix/NetLab-Model/blob/v0.5.0/README.md)
file: what a run simulates, how it measures the result and which models it
accepts. The [language
reference](https://github.com/networmix/NetLab-Model/blob/v0.5.0/docs/language.md)
of NetLab-Model defines the fields of the model itself. The last sections cover
the [command](#standalone-command), the [protocol
agents](#native-protocol-agents) inside the simulator and the [checks of an
installed wheel](#installed-wheel-checks).

## Model time questions

Install `netlab-sim[model]`, which adds `netlab-model>=0.5.0,<0.6`. The [worked
example](../README.md#answer-a-time-question) in the README contains a complete
model and shows how to ask a question, run it and attach the answer.

`netlab_sim.frontend.run` takes a request that `netlab_model.ask` has bound to a
`loss_over_time` question and returns a result for `netlab_model.attach`. Its
optional arguments are:

| Argument | Meaning |
| --- | --- |
| `outputs` | [Delivery, fullest directions and forwarding-table captures](#numbers-and-forwarding-captures), the [steps of the recovery](#steps-of-the-recovery) and [link load series](#direction-load-series) |
| `gate` | The callback that answers the [static questions of a maintenance gate](#answering-a-gate) |
| `controller` | The callback that places the [tunnels of a mesh](#tunnels-and-their-controller) |
| `repeatable_controller` | Whether the controller's answer [depends only on topology and offers](#tunnels-and-their-controller). `False` by default |
| `baseline_iterations`, `event_budget` | Limits on the [preparation and the length of a run](#coverage-and-convergence) |

`netlab_sim.frontend.check_request(request, *, gate=None, controller=None,
repeatable_controller=False)` checks a bound time question before it is saved or
run for measurements. It advances the same events as `run` so it can report a
refusal caused by transient forwarding. It returns `None` on success. Use `run`
to get measurements, including whether forwarding settled within the horizon.

One refused run refuses the whole question. Once the failure at time zero has
begun, `run` and `check_request` use `RunRefused`, a subclass of
`netlab_model.Refused`. Its `causes` lists the `failure`, `effect` and
`element` of each cause at time zero, and its messages name the failed elements.
Messages about missing facts keep their own text and source location. Before
the failure begins, or if the refusal reports only missing facts, the exception
is a plain `netlab_model.Refused`.

Every run starts from the settled network of the model. At time zero it applies
its failure case, and from then on outages, random failures, maintenance and
changes in demand take effect on one clock. NetLab-Model draws all random values
from the `seed` of the question, so `run` takes no seed.
Consecutive runs with the same initial offers can share the settled start,
including the protocol state of built-in Open/R and BGP agents. A run with
pending work at the end of preparation settles independently of other runs.

Sim counts traffic in whole units of `units.resolution`, which must be written
as a power of two, such as 1 or 0.5. An offer rounds up to whole units and the
capacity of a link rounds down: at resolution 1 a link of 2.5 carries 2. A link
whose positive capacity comes to less than one unit, for example after some of
its circuits have failed, is refused with the rule `range`. So are a capacity
and a sum of all offers of more than 2^53 units, for which a larger
`units.resolution` is needed.

### Calculating ranges of runs

The runs of a question can be calculated in parts, for example in several
processes. `netlab_sim.frontend.TimeRuns(request, **options)` accepts the same
options as `run`. Its `count` is the number of runs in all studies together, in
study order, and `run_range(start, stop)` calculates those from `start` up to
but not including `stop`.

Each process prepares its own `TimeRuns` from the same request and options. If
it keeps that object and its callbacks for several ranges, it also keeps the
settled start and its caches. When a range is assembled, Sim checks that it
belongs to the same model, question and solver settings. It cannot check the
rest, so the caller has to use the same source files, earlier answers, gate and
controller for all ranges, and callbacks that give the same answer for the same
input.

`TimeRuns.assemble(ranges)` joins the ranges into one result for
`netlab_model.attach`. They must cover every run once. If a range was `refused`,
`assemble` raises the first refusal in run order, and the runs after it are not
needed. The event budget applies to each run and the [size limit of load
series](#direction-load-series) to the whole question. `RunRange.seconds` gives
the elapsed time of each run with any warm-up it needed, without the
preparation of the question, the transfer of the range and the assembly.

### From a failure to new forwarding

Three timers separate a failure from the new forwarding table:

1. A router reports the loss of a port after its `detection_time`.
2. The routing domain calculates new routes after its `spf_delay`. Changes
   learned while a calculation is pending are included in it.
3. The router installs the new table after its `fib_update_time`. If a newer
   table becomes ready in the meantime, it is installed instead, at the time
   already set.

With a `detection_time` of 20 ms, an `spf_delay` of 10 ms and a
`fib_update_time` of 50 ms, traffic therefore follows the new routes 80 ms after
a link cut. Open/R and BGP add timers of their own, described under
[Open/R](#openr-in-a-model) and [BGP](#bgp-in-a-model).

What happens to the traffic before the new table is installed depends on
`local_repair` of the sending router. Without it, the share assigned to a failed
next hop is lost. With it, the router selects only among the next hops whose
ports it still considers up as soon as it detects the failure, and keeps their
relative weights. The installed table does not change. If no usable next hop is
left, the router goes back to all of them with their original weights, and the
traffic is lost on the failed ports. Next hops excluded by a hard drain are left
out in every case, so traffic has no next hop when a drain excludes all of them.

For example, a router forwards over three links and two of them fail. Once it
has detected both failures it uses only the third link. If the third link then
fails as well, a [recorded table](#numbers-and-forwarding-captures) shows all
three links again, although none of them carries traffic. If a failure affects a
group that still has a usable next hop, the model must state `local_repair` for
that router, or the question is refused.

When a router stops, each neighbour reports the loss after its own
`detection_time`, independently for each link. If the router returns before any
of them has noticed, it keeps its tables, protocol sessions and pending
detections. Otherwise it sees at once which of its ports went down while it was
off, and under Open/R and BGP it starts again with empty tables and new
sessions.

Only a `down` failure is visible to routing. Elements that `drop` traffic keep
their ports up and continue to attract it until a [health
policy](#health-policies) withdraws them.

### Supported routing

A model may have one routing domain, and it must contain every router. Domains
that only group elements, for example for limits on maintenance, do not count.
The domain can use:

- `shortest_paths`, with equal shares or a weight table;
- [`open_r`](#openr-in-a-model);
- [`bgp`](#bgp-in-a-model), with `igp: shortest_paths` or `igp: open_r` inside
  each AS;
- any of these with [`centralized_te` meshes](#tunnels-and-their-controller)
  beside it.

Routers install every equal-cost next hop, including parallel links, without a
limit on the size of the group. Under BGP, `multipath: false` limits a router to
one BGP path.

`admission: none` is the usual setting. `admission: controlled` is accepted
without meshes and only as long as every link can carry all the traffic offered
to it; otherwise the run is refused, naming the direction and the demands.

A router that has no entries in a weight table splits traffic equally. A router
with entries needs one for every next hop it installs while a demand can reach
it over hops of positive weight, which during convergence can include a link
back towards the source. This applies to the tables as they stand after all
events of an instant, time zero included. A missing weight refuses the question
and names the router, the link, the time and the failed elements. A next hop of
weight zero gets no traffic, and if all installed weights are zero the traffic
is lost at that router.

Sim also refuses:

- `units.resolution: auto`;
- metrics of zero, and positive capacities that differ between the two
  directions of a link; a link may have capacity in one direction only, except
  under BGP or Open/R;
- a `down` failure of a single direction; a `drop` can affect one direction;
- pinned routes and traffic engineering outside a mesh;
- demands that `combine` several sources or destinations.

NetLab-Model refuses demands with `exclude` in time questions. The model has no
fields for SRv6 locators, SIDs, policies or steering; Sim creates those that
tunnels need.

### Open/R in a model

`netlab_sim.frontend.open_r_timers(request, domain)` returns the Open/R timer
values for a routing domain in a time request. Pass its row in the model's
domains table. The values include the built-in defaults and use the model's
time unit, as do the timers in YAML.

To run Open/R alone, write `forwarding: {routing: open_r, admission: none}`. To
use it as the IGP under BGP:

```yaml
domains:
  backbone:
    nodes: '**'
    spf_delay: 10
    decision_delay: 10
    forwarding: {routing: bgp, igp: open_r, admission: none}
```

`decision_delay` and the AS numbers belong to BGP and are omitted for Open/R
alone. Every link needs capacity and a positive `delay` in both directions. The
delay determines when a routing message arrives.

Each router calculates routes from its own link-state database. A link is used
when both ends advertise each other on it, and it costs the larger of the two
advertised metrics. A soft drain adds the domain's `metric` increment on the
sending side before that comparison, and the increments of a router and of its
port add up. Open/R supports no other drain: `hard` and `last_resort` are
refused. Under BGP a soft drain also needs `as_path_prepend`.

The timers are fields of the domain in the model's time unit. The defaults below
are in milliseconds.

| Field | Default (ms) | Effect |
| --- | ---: | --- |
| `link_down_delay` | 1 | Time from the detected loss of a port until Open/R acts on it |
| `link_up_delay` | 100 | Time from the return of a port until discovery starts on it |
| `linkflap_initial_backoff`, `linkflap_max_backoff` | 60000, 300000 | A port that goes down gets the initial penalty, which runs from the detected loss and not from the return. Discovery on the port waits until both the penalty and `link_up_delay` have passed. Another failure within the maximum doubles the penalty up to that maximum. A port that is down from the start has no penalty. Zero for both disables it |
| `fastinit_hello_time`, `hello_time` | 500, 20000 | Discovery sends its first probe one fast interval after the port becomes eligible, repeats it at the fast interval six times and then at the normal one |
| `hold_time` | 30000 | How long a neighbour stays up after its last heartbeat. Heartbeats are sent every third of the smaller hold time of the two ends |
| `adjacency_delay` | 1000 | Time during which new adjacencies and changed metrics, soft drains included, are collected before they are published. Reverting a metric does not move the deadline. The loss of an established neighbour is published at once, together with everything collected so far |
| `spf_delay`, `debounce_max` | required, 250 | Time from a topology change to the route calculation. Every further batch of updates during the wait doubles the delay and restarts it, until it reaches `debounce_max` (or `spf_delay` if that is larger); from then on the deadline stays. With `spf_delay: 0` the calculation is immediate |
| `route_delete_delay` | 1000 | How long an unreachable route is kept. A replacement route cancels the deletion |

As an example, S sends 80 Gb/s to D over a direct link of cost 1 and can also
reach it through A over two links of cost 2. All links have a delay of 1 ms,
`detection_time` is 20 ms, `spf_delay` 10 ms and `fib_update_time` 50 ms. When
the direct link fails at zero, both ends notice at 20 ms and publish at 21 ms,
so S would calculate routes at 31 ms. At 23 ms the publication of D arrives
through A, which doubles the delay and moves the calculation to 43 ms. S
forwards through A from 93 ms on and has lost 7440 Gb/s·ms.

A port failure and the withdrawal of a route are separate events. The failure
affects forwarding as soon as the router detects it, while the route stays in
the table until Open/R replaces it or `route_delete_delay` ends. A port change
alone therefore does not start the installation of a new table.

To see this, remove the path through A from the example, so that nothing
replaces the route when the direct link fails. If the port returns at 1000 ms,
before Open/R withdraws the route at 1031 ms, traffic resumes at 1000 ms over
the kept route. The withdrawal takes effect at 1081 ms, and the traffic is lost
again. The routers rediscover each other at 60522 ms, and traffic resumes at
61583 ms, when S has installed the new route. The penalty of 60000 ms runs from
the detection at 20 ms, so a return at 41000 ms gives the same end of the loss,
while a return at 70000 ms moves it to 71663 ms. Sim does not model rediscovery
of the neighbour for forwarding over a kept route.

Sim models a single area with static costs and follows [Open/R
81dae4c](https://github.com/facebook/openr/tree/81dae4ca2/openr). The profile is
deterministic: hellos have no jitter, and messages that arrive at the same
moment are processed together. Each router opens its own session to each
neighbour over the first adjacency that comes up and keeps it there until that
adjacency goes down, then moves to another one if there is any. Ties are broken
by port order. The two ends can thus use different parallel links. A new session
exchanges the whole databases, and later updates are flooded over it.

Heartbeats start at time zero in a settled model. A `drop` failure does not stop
protocol messages. If detecting a port failure takes longer than `hold_time`,
the heartbeats can expire first. A router that returns after a reported outage
starts over without penalties on its own ports, while its neighbours keep
theirs. Graceful restart, the initialization barrier, TTL refresh, rate limits,
programming failures, RTT measurement and wire encoding are not modelled.

### BGP in a model

With `routing: bgp` every router of the domain is a BGP speaker. NetLab-Model
derives the sessions: one over each link between two ASes, and a full mesh
between the loopbacks inside each AS. The IGP runs only on links inside an AS.
The domain needs `decision_delay`, the time from noticing a change to the new
BGP table and the updates that report it, and `spf_delay` if it has links inside
an AS. For comparison, BGP++ batches changes for 200 ms by default. Every link
needs a positive `delay`, which is the time a routing message takes in that
direction; user traffic is not delayed by it. Every link also needs capacity in
both directions, whichever IGP the domain uses. A carrier fails for both
directions at once, so `effect: down` on one of them is refused. To lose user
traffic in one direction while routing messages still pass, use `effect: drop`
on that direction.

The following fabric has one AS per leaf and one for both spines:

```yaml
units: {rate: Gb/s, time: ms, resolution: 1}
network:
  nodes:
    L1: {asn: 65001}
    L2: {asn: 65002}
    L3: {asn: 65003}
    S1: {asn: 64512}
    S2: {asn: 64512}
  links:
    up: {ends: [[L1, L2, L3], [S1, S2]], capacity: 100, delay: 1}
rules:
  - {nodes: '**', set: {detection_time: 20, fib_update_time: 50, local_repair: true}}
domains:
  dc:
    nodes: '**'
    decision_delay: 10
    forwarding: {routing: bgp, admission: none}
    drain: {soft: {as_path_prepend: 1}}
demands:
  web: {source: L2, destination: L1, rate: 80}
failures:
  L1-S1: {links: {link: up, from: L1, to: S1}, effect: down}
  S1: {nodes: S1, effect: down}
maintenance:
  work: {select: {nodes: S1}, phases: [{drain: soft}], duration: 600}
questions:
  cut: {type: loss_over_time, demands: web, failures: L1-S1, horizon: 1000}
  drained:
    type: loss_over_time
    demands: web
    horizon: 1000
    maintenance: [work]
    outages: [{failures: S1, start: 300}]
```

`cut` loses 40 Gb/s for 91 ms, 3640 Gb/s·ms in all. S1 notices the cut at 20 ms,
decides at 30 ms and has a table without a route to L1 at 80 ms. Its withdrawal
reaches L2 at 31 ms, and L2 decides at 41 ms and installs its new table at 91
ms. Until then L2 sends half of the traffic to S1, where it is lost as `down`
before 80 ms and as `no_route` after that. `drained` loses nothing, because L2
has moved its traffic to S2 before S1 goes off.

**Choice of a path.** A router prefers a shorter AS path, then a path from an
external peer, then the nearest next hop by IGP cost. It ignores paths that
contain its own AS number more than `allowas_in` times, which is 0 unless the
model says otherwise. Every occurrence counts, also those that a drain adds, and
the limit is the same for external and internal peers. With `multipath`, the
default, traffic uses all paths that are still equal, even through different
ASes; otherwise it uses one of them, over all equal IGP paths to its next hop.

**Advertisement.** A router advertises only its best path, and a path learned
from an internal peer is not passed to another internal peer. A router with
`ebgp_export: own` announces to external peers only paths that are empty before
it adds its own number, which lead to the addresses of its own AS, and to
internal peers the same as any other. If several paths are equal, one that has
not been lengthened by a drain inside the AS comes first, then the one with the
lower AS numbers, compared from left to right, and then the one from the peer
listed first: external peers before internal ones, each in the order of the
routers.

**Next hops.** The next hop of an internal path is the loopback of the router
where traffic leaves the AS, and it is followed through the IGP. When the IGP
installs another route to that loopback, forwarding of the BGP routes that use
it changes with the same table, even if the next BGP decision is still to come.
A change among equal-cost IGP paths needs no BGP decision at all. When the IGP
withdraws the route, the BGP path becomes unusable. An external path follows its
own port instead. It is lost as soon as the router detects the failure, whether
or not an IGP calculation is pending: if a table is due at 100 ms, an external
port lost at 80 ms is already missing from it, even when the IGP calculates
routes only at 110 ms.

**Sessions.** Both peers try to open a missing session, and the first attempt
that succeeds serves both; if both succeed at the same instant, there is still
one session. This has the effect of collision resolution (RFC 4271, section 6.8)
without a separate exchange. An attempt between external peers takes one delay
of the link. An attempt between internal peers waits until there is a path
between the loopbacks in both directions and then takes the longer of the two
delays. A session ends when a router notices that its port went down, even if
the port is up again by the time the router acts. The peer is told as soon as
the port is up, and a new session starts with the whole table. If an internal
session loses its path, the session and its messages wait for a new one. If it
loses only one direction, the router that still has a path to its peer goes on
using the routes that it heard before. There is no BGP Hold Time, so a session
without a path never expires, however long the IGP and the forwarding tables
take to restore one.

**Drains.** A soft drain lengthens paths by `as_path_prepend` copies of an AS
number. External peers see additional copies of the router's own number.
Internal peers see a reserved number, which no router of the model uses. The
drained router's own choice of paths does not change. Drains of a router and of
its link add up.

BGP opens its sessions and settles during the 3600 s before time zero. If a
decision, an installation or a message is still pending at zero, the run reports
`incomplete_baseline`. After zero, a run converges only when no message is on
its way.

Apart from `ebgp_export` and `allowas_in` there is no routing policy. All paths
have the same LOCAL_PREF, and an AS carries transit traffic by default. Hold,
connect-retry and advertisement timers, MED, ORIGIN, communities, route
reflection and IPv6 prefixes are not modelled.

**Without a clock.** NetGraph answers a placement or a scale question about the
same domain with the state in which such a run settles, using the [shared
rules](#shared-bgp-rules) and no timers. It gives no result for a case that can
settle in different states after different events, and none if the losses on
full links do not settle; see [settled
BGP](https://github.com/networmix/NetLab-Model/blob/v0.5.0/docs/language.md#settled-bgp).
A time question answers for one order of events and also gives the loss during
the transition.

### Tunnels and their controller

The demands of a `centralized_te` mesh are carried by strict SR tunnels that a
controller places. Sim simulates the cycle of the controller and the routers,
and leaves the choice of the paths to a callback:

```python
def controller(request: ControllerRequest) -> Sequence[netlab_model.Tunnel]: ...

result = run(request, controller=controller)
```

`netlab run` supplies a controller that places the tunnels with NetGraph. A
question that uses a mesh is refused without one, and other questions ignore the
argument.

**What the controller sees.** A `ControllerRequest` has the number of the read
(`cycle`), its `time`, the `topology` and the `offers`. An offer is the traffic
that a head sends into a mesh towards a tail at that instant, including what is
lost on the way. A group without traffic has an offer of zero and still gets
tunnels. Each direction of the topology has `loads`, the traffic beside the
meshes that it carries, as pairs of a priority and a rate. Only priorities older
than that of some mesh are given, since no other traffic can change the
placement.

The callback returns `netlab_model.Tunnel` records with tuples in `links` and
`lsps`. Link, head, tail and LSP numbers are built-in Python `int` values. Each
path uses the links of the given topology, visiting each router at most once,
for a head and tail in `offers`. The LSP numbers range from 0 to one less than
the `count` or `up_to` of the mesh. A path and a number occur once for a mesh,
head and tail. The next call occurs when the topology, an offer or a load
beside the meshes has changed.

Every run asks for the healthy tunnels again before time zero, so a callback
that remembers its choice can start each run afresh at `cycle` 0. If the answer
depends only on `topology` and `offers`, and not on `cycle`, `time` or earlier
calls, pass `repeatable_controller=True`. Consecutive runs whose demands offer
the same at time zero can then start from one settled network, and the callback
is asked for its healthy tunnels once for that starting network. Sim cannot
check this promise: with a callback that remembers earlier calls, the loss of
one failure can depend on the failures studied before it. The controller of
`netlab run` is repeatable.

**How traffic is divided.** All units that enter the group of a mesh towards a
tail form one sequence in demand and leaf order, and take the LSPs in use in
turn, in the order of their numbers. On a full link the LSPs of a demand leaf
share what that leaf may pass, and on a tie the lower number goes first. LSPs of
different heads each count separately there, even if they have the same number
and tail and continue over the same links. A placement divides traffic by the
same rule, so a settled run gives its rates.

With `shortest_paths` the topology contains the links inside the AS that neither
end has detected as down, with the metric that each end advertises and the
current capacity. With Open/R the controller reads the databases of all enabled
routers, even if the network is partitioned, and takes the newest publication of
each router. As in the route calculation, a link needs both ends to advertise it
and costs the larger metric, soft drains included. A read can come before a
change has been published. The last publication of a router that is off can
survive in the databases of others, since publications do not expire, but its
neighbours withdraw their side of the link. A router that restarts replaces what
it published before. If all routers are off, the topology is empty.

**When tunnels change.** The first read comes `controller_phase` after zero, and
the following ones every `controller_period`. The phase is a whole period for
`worst`, the default, half a period for `mean`, or the time written. Routers
receive the new tunnels `controller_delay` after the read, and each replaces all
its groups at once when its own `fib_update_time` has passed, regardless of the
others. If the tunnels of a later cycle arrive while a router is still
installing, they take the place of the earlier ones in the same table at the
same time. Before time zero the controller reads repeatedly until its tunnels
stop changing; if they do not, the run is an `incomplete_baseline`.

**Which tunnels a flow takes.** A router first finds the route, whose next hop
names the tail, and the mesh of the demand then selects the group of tunnels to
that tail. For this, every router has a second loopback in the IGP. Under BGP it
is the next hop of the prefixes of meshed demands, while other prefixes use the
first loopback. Under BGP a mesh has groups between every two routers of an AS
that have an external peer or are an end of one of its demands, unless no link
of the AS joins the parts in which they are. Under `shortest_paths` and `open_r`
it has them between the ends of each demand.

**Who notices a failure.**

| What fails | What happens to the traffic |
| --- | --- |
| A link at the head | With `local_repair` the head stops using the tunnel when it detects the failure |
| A link further along | The head does not notice, and the share of that tunnel is lost until the controller replaces it |
| Every tunnel of a group | The traffic does not move to another mesh or to the IGP. It is lost as `down` while the failed tunnels are installed, and as `no_route` once the controller has removed them |
| The tail | BGP follows the second loopback through the IGP, not through the tunnels. When the IGP removes the route, under Open/R after `route_delete_delay`, BGP takes another exit |
| The head | After its neighbours notice the outage, the controller withdraws its groups until its next answer. On a quick return, the installed FIB can still forward until the router takes the withdrawal into its table |

For example, a head sends 40 Gb/s over two tunnels, and a link in the middle of
one of them fails at zero. With a period of 30000 ms, a `controller_delay` of
1000 ms and a `fib_update_time` of 50 ms, it loses 20 × 31050 = 621000 Gb/s·ms.
If the first link had failed, with a `detection_time` of 20 ms and
`local_repair`, the loss would have been 20 × 20 = 400 Gb/s·ms.

A segment list holds six links. A longer path continues from a binding SID on
the router after the sixth link. That router installs its part first, after a
pending route calculation if there is one, and the head follows, so its new
groups take one more `fib_update_time`. Other heads do not wait. The controller
withdraws a binding SID only when no head has a list with it in its forwarding
table any more, including a head that returns after an outage with an old table.

**In the results.** The run record has
`controller: {period, delay, phase, mode}`, where `mode` tells how the phase was
written. A `tunnel_down` event names each tunnel broken by a failure or by work,
and the first failed link on it. A `tunnels_installed` event follows when every
router that a cycle changes has its groups, or those of a later cycle, and lists
the tunnels that the cycle `removed` and `added`. The event of a later cycle can
come first if it changes only faster routers, and a cycle without changes has
none. A run does not converge while the controller has yet to read a change.

With [`Outputs(recovery=True)`](#steps-of-the-recovery) the record also says
which cycle of the controller each new table of a head comes from.

**Limits.** Meshes and the forwarding beside them need `admission: none`. A
question can use up to 63 meshes, and their heads must have `switchover: false`.
Maintenance beside a mesh needs Open/R as the IGP. The work can leave its target
in service, take it down or drain it softly with a `metric`, under BGP also with
`as_path_prepend`. The controller keeps its schedule during maintenance. A
forwarding table cannot describe tunnels, so a capture reports
`unsupported_capture_action`.

### Traffic accounting

Offers, loads and capacities are payload rates in the rate unit of the model. A
direction whose effective capacity is zero carries nothing.

When a link cannot carry everything, leaves with a lower priority number are
served first. Among leaves of one priority, each unit of capacity goes to the
leaf with the greatest ratio of arriving traffic to one plus the units it has
already been given. Offers of 4 and 12 on a link of 12 thus pass 3 and 9 at
resolution 1. Each pair of a `pairwise` demand competes as a separate leaf. The
units of a leaf are divided by the same rule among the ways its traffic arrives,
where each tunnel counts separately. If traffic crosses a link again later on
its path, the first crossing is served first. The rule also divides traffic
among the next hops of a group, using their weights.

Exact ties between leaves go by demand address, then leaf number. Next hops
are compared by the name of the next router, and tunnels by the first
routers at which their paths part. Link names matter only between parallel
links.

A failed source or destination excuses its own traffic at once, in a mesh as
well. Excused traffic counts neither as loss nor as downtime. The failure of a
router or link in between excuses nothing. Demands that NetLab-Model discards,
such as one from a node to itself, use no capacity and have no rows for delivery
or loss.

Traffic that returns to a router it has already passed is lost on the link that
closes the loop, after it has used the capacity of that link once. Other shares
of the demand continue. A router recognizes traffic by what it looks up. Traffic
that arrived in a tunnel ending at the router and comes back outside a tunnel is
therefore in a loop, and so is traffic that returns to the head of its tunnel. A
router in the middle of a tunnel has not looked at the packet inside and does
not recognize it.

A router outside a loop splits all traffic of a leaf together, from whichever
links and LSPs it arrives. Inside a loop, it splits the traffic that arrives by
each path separately, in whole units and by the same weights. If a link there is
full, it can be ambiguous which of these units it passes and so where they are
lost. Sim then refuses the question and names the router and the demand.

Links can lose traffic for each other in a ring. Sim settles them in the order
of a placement question: links without such a ring one after another along the
traffic, and the links of a ring together, in rounds that start from nothing
carried. If traffic that is in a loop crosses links of a ring there, the rounds
of that ring start from all that arrives. Other rings are not affected. If the
rounds do not settle, before time zero or later, Sim refuses the question and
names the moment, the priority, the demands and the links. See [sharing within a
priority](https://github.com/networmix/NetLab-Model/blob/v0.5.0/docs/language.md#sharing-within-a-priority).

### Demand over time

A run reads its first offers at time zero and then changes them at every step of
the [demand
profiles](https://github.com/networmix/NetLab-Model/blob/v0.5.0/docs/language.md#demand-profiles).
Each offer is rounded to whole units before it is split among endpoints. The
control run follows the mean values, and a drawn run follows its own draws,
including any `redraw`.

Every step is recorded as a `demand_change` event with the name of the demand,
even if the rounded offer stays the same. Such an event does not interrupt the
quiet interval that [convergence](#coverage-and-convergence) requires.

When the offers of an earlier step return while the network is unchanged, for
example on the second day of a daily profile, Sim reuses the placement it has
already calculated. It keeps at most 64 placements per run, and fewer on large
networks. This affects only the running time.

### Maintenance and gates

A question with a list under `maintenance` runs the tasks of those plans
together, subject to their windows, limits and gates. Plans, windows, phases and
notices are defined in the [language
reference](https://github.com/networmix/NetLab-Model/blob/v0.5.0/docs/language.md#maintenance-in-time);
this section describes how Sim schedules the work. The map form, such as
`{upgrade: {any: 1}}`, instead studies each task alone: it starts at zero
without regard to windows, limits and gates, while health policies stay active.

#### Health policies

A health policy observes groups of elements. `min_up` counts the members that
are not down, and `min_passing` those that are neither down nor dropping
traffic. Neither needs traffic to be present, and a drain changes neither count.
A policy without `phases` only records when its groups are unhealthy.

The following policy drains a router that has been unable to pass traffic for
five seconds, whether it was `down`, in `drop` or first one and then the other,
and returns it once it has been healthy for two seconds:

```yaml
health:
  silent:
    nodes: '**'
    require: {min_passing: 100%}
    for: 5
    hold: 2
    phases: [{drain: hard}]
```

If a router fails on [1, 10), its group is unhealthy on [1, 10) and drained on
[6, 12). If it is repaired at 6, it is not drained. If work that starts at 6
takes it down again, however, the violation continues without interruption and
the drain begins then.

#### The order of events at one instant

All events of an instant take effect together, before anyone reacts to them. Sim
first completes the work that ends, then applies failures, repairs and new
offers, evaluates the health of the groups and only then starts new work. If a
link fails at the very moment its maintenance ends, it therefore stays down
throughout.

#### The queue

Tasks and the drains of health policies wait in one queue. A task becomes ready
when its first window opens in which it fits as a whole, and a drain when the
policy's `for` expires. The earlier one goes first, and `order` decides between
those that become ready at the same instant. If two such actions cannot both
start and nothing ranks them, the run ends just before that instant as
`disputed`, and its `reason` names the `instant` and the competing `members`.
This includes an action that could start only if several equally ranked ones
stepped aside together. If such a conflict appears only in the projection of a
gate, the task waits, since a repair may still prevent it.

A task starts if all of these allow it:

- `max_parallel` of its plan, which counts the running tasks, including those
  with `phases: []` that leave their target in service;
- `max_unavailable` of every domain, which covers the tasks of all plans
  together. A limit that is already exceeded does not stop a task that takes no
  further place;
- `require` of its plan, checked on the target before the start;
- the `gate` of its plan.

A drain of a health policy waits only for the domains named in its
`respect_limits`.

When a waiting task is refused and something else then starts, ends or recovers
at the same instant, Sim tries the waiting tasks again in the same order,
because the change may have cleared the reason. For example, another shutdown
can move traffic to a spare path, or withdraw a whole group so that work on
another of its members takes no further place.

A task can return to the queue until its first `down` phase begins, since the
gate is asked again immediately before that. From then on it completes all its
phases, even if a limit is broken in the meantime. A task that returns starts
its preparation from the beginning.

The events record every phase and every wait with its reason. A wait is recorded
again only when something else holds the task. For each plan,
`TimeRunResult.tasks` counts the tasks `done`, `not_started` and `not_finished`
and gives the `end` once all are done. A task that is not done when the run ends
also has a `task_never_started` or `task_still_running` event at the end of
coverage, even if the run stopped early. A task that ends exactly there counts
as done, although the event of its end is no longer part of the run.

#### What a gate checks

A gate lists health policies and static questions. Before a task starts, and
again before it takes its target down, Sim projects the run from that moment to
the end of the work and of everything that follows from it, such as the drain
that a health policy starts because of the work and later releases. The
projection contains the running tasks, all their phases, the timers of the
health policies and the outages that have been announced with `notice`. A
failure that has not been announced lasts to the horizon, because nobody knows
when it will be repaired. A task that would end after the horizon, or that would
leave a health policy waiting to act after it, does not start.

A **health policy** in a gate must hold for every group in which the task takes
a member that was available. It must hold at once, without the delay of its
`for`, and throughout the projection. This includes members that go down only
together with other work, such as a link whose two cables are repaired at the
same time. `counts` of the policy decides whether failures, work or both are
taken into account.

A **static question** is asked in each projected state in which the task makes a
difference to the network. The question brings its own demands, so work can be
checked against a forecast that is larger than the offer of the run. It is also
asked at every moment within the projection when those demands change. Its own
failures come on top of the state: when two rails of a link are redundant and
work takes one of them, forwarding does not change, but a question about one
more cut sees that the next failure would break the link.

To find where the task makes a difference, Sim compares the projection with one
that lacks the task. The following cases are results of that comparison:

- A second soft drain of an element that is already drained counts only from the
  end of the first.
- Work from 4 to 6 is not blocked by a peak that begins at 6, if the network at
  6 is the same without the work.
- If failures or other shutdowns keep the whole target down anyway, the task
  raises no question. Once an announced repair would bring the target back, it
  does. An installation that alone would end the `down` failure of its target
  asks nothing for the same reason, while the checks of other tasks see the
  repair.
- A task that takes nothing down (`phases: []`) is checked from its start to
  just before its end.
- A target that drops traffic still attracts it, so draining it can overload its
  neighbours and is checked. Installing a value that ends the drop is allowed at
  once, because both projections contain that repair. A drop that outlasts the
  installation gives no such exemption. Other effects of the same task, such as
  a drain or a lower capacity, are still checked.
- A task can be the reason for a drain that begins after it. Suppose a policy
  drains a group after four seconds down and releases it three seconds after
  recovery. An announced cut from 17 to 21 alone ends just as the group would be
  drained, so the group stays in service. With work on the same target from 15
  to 17, the group is drained at 19 and released at 24, and the gate checks the
  time up to 24.

While a task is being considered, the questions of running tasks whose work
still affects the network are asked as well. After a change, Sim also checks the
running tasks together. If something in their gates no longer holds, they
continue, but no task with a target in service starts until it does.

A refused task is tried again when the state of the network changes, and at the
start time that would move one of its phases to a known change. If demand falls
at 12, and a health policy softens the drain of the target 10 seconds after the
task has started, a start at 2 can be the first one that holds. If the target
goes down after two seconds of preparation and an announced repair comes at 9,
the task is tried at 7. For the end of another task Sim waits until it has
happened, since that task may be interrupted.

#### Announced outages

`notice` on a fixed outage says when its start and end become known. The outage
`{failures: cut, start: 5, end: 9, notice: 3}` gives an `outage_notice` event at
2 for each affected element. It has the same `element` as the later
`outage_start`, the failure as its `cause`, the `start`, and the `end` if the
repair comes before the horizon. A notice never comes before zero. With
`notice: 0` it immediately precedes the outage at the same instant. An outage at
or after the horizon has none. A notice changes neither forwarding nor the quiet
interval, but Sim reconsiders the waiting work. A task that is already preparing
continues until the check before its shutdown.

#### Answering a gate

Health policies are checked by Sim itself. For static questions, pass a callable
as `run(request, gate=gate)`; `netlab run` supplies one that uses NetGraph. It
receives a `GateRequest`:

| Field | Content |
| --- | --- |
| `questions` | The names of the questions to ask |
| `time`, `case` | The time of the check and the state of the network then |
| `candidate` | The task that wants to start or to take its target down. `None` when running tasks are checked again |
| `admitted` | The tasks that have already started at this instant |
| `states` | The projected states, each as `(at, case)` |

For each question and each `(at, case)`, call
`netlab_model.ask(model, name, base=case, at=at)` on the model of the request
and solve it. If `at` equals the horizon, add `before=True` to read the last
value within the run. Return a `GateResult` tuple with an entry for each
question that does not hold, made with `netlab_model.gate_violations` or
`netlab_model.gate_refusal_reason` and marked with the `at` of its state, or
`()` if everything holds. When different questions apply to different parts of
the projection, Sim makes a separate call for each.

If demands are constant and nothing has been announced, each distinct state
appears once, with the first instant at which it occurs. Sim does not repeat a
refused call while the network and the projection relative to the start stay the
same.

A violation makes the task wait. A question that is refused ends the run just
before that instant with the status `gate_refused`; the run keeps its
measurements and the diagnostics. An exception raised by the callback reaches
the caller of `run` unchanged. The [standalone command](#standalone-command) has
no callback and refuses plans whose gate has static questions, unless the
question studies each task alone and so ignores gates.

### Campaigns

A
[campaign](https://github.com/networmix/NetLab-Model/blob/v0.5.0/docs/language.md#campaigns)
brings new attribute values or link capacities to groups of elements in stages.
The maintenance plans named in `via` do the work, with their own windows,
phases, limits and gates. This section describes how Sim carries it out.

#### Installations

An element has one installation at a time. When it starts, the task takes all
changes that are due on the element through the same plan, and the new values
take effect when it ends. If a later campaign takes over a field in the
meantime, Sim checks after the end what is still to be installed. A new failure
of the element interrupts the task and leaves the old values in place. An
element that already has the value needs no work.

At equal readiness and rank of the plan, the earlier campaign goes first. Within
a campaign, `first` and `any` give the order of the elements. Elements without
an order, or campaigns with the same `start`, can make the run `disputed` when
they compete for the last place.

#### Stages, pauses and rollback

A stage is complete when its `done` share has had the values and been healthy
for the whole `hold`. A campaign that is sick starts no installations. If it
stays sick for the `after` of its `rollback`, it is closed, and the elements go
back:

- If a later campaign has reached the element and is not sick, its installation
  comes next, even if it has to wait for a window.
- Otherwise the rollback plan restores the value that was last installed on the
  element by a campaign that is still open, or the initial value. This can be a
  version that has failed here before. An earlier campaign whose value was never
  installed here has to install it by a task of its own afterwards.
- If the rollback would not change the value, nothing is restored, and the
  campaign that now owns the element can start its installation at once.

If the later campaign recovers while a rollback is waiting, the rollback is
withdrawn with a `task_withdrawn` event. A rollback that is already running is
completed. Running tasks also keep their order when their campaign pauses before
they take the target down.

#### Capacity

`set: {capacity: 20}` installs a rate of 20 in both directions of a link, in the
rate units of the model. Sim checks every such rate against `units.resolution`
before the run. Failed circuits reduce the new capacity in proportion: with half
of its circuits working the link carries 10, and after the repair 20. A tunnel
controller sees the current capacity at its next read.

A gate sees the new capacity from the end of the installation. A reduction can
do harm at any later time, so the projection then reaches to the horizon; an
increase does not extend it. For example, a reduction from 20 to 10 takes four
seconds and leaves the link in service. Demand rises from 8 to 12 at 6 and
returns to 8 at 12. A gate without loss lets the work start at 8, so that the
lower capacity applies from 12.

#### Failures that follow a value

An outage whose failure set matches a value depends on what is installed. Values
installed at the same instant are all in place before such failures are
determined, and the health of campaigns is judged after all failures and repairs
of the instant. A failure with `while: matches` ends when the element no longer
has the value. A failure with a repair time lasts for that time, even if the
value is replaced. After the repair, the same installation does not fail again;
a new installation starts a new exposure, also during a repair.

In `require` and in a gate, `min_up` does not count such a failure if an
installation that would end it is waiting. The projection of a gate assumes that
campaigns make no new decisions.

Since an unannounced repair is unknown to the gate, work on a failed element can
last longer than the failure itself. For example, each of two parallel paths can
carry all 12 Gb/s. R1 is down from 0 to 2 s and R2 from 1 to 30 s, so without
work they are down together for one second and 12 Gb are lost. Work on R1 that
starts at 0 and keeps it down until 10 s raises that to 108 Gb, even if its gate
has `max_loss: 0`.

#### Records of a campaign

`task_start` and `task_end` record the values of an installation, and further
events record interruptions, withdrawn waits and changes in the health of a
campaign. `campaign_affected` names the elements affected for the first time,
and `campaign_sick` all that currently count as sick. When these change without
the campaign recovering, there is another event, but the time until rollback
continues. One element can complete several tasks.

After `netlab_model.attach`, `campaigns` of a run holds the history of its
stages and health, and `values` how many elements had each value over time, with
the largest number of different values at once (`most`) and how long it lasted
(`most_time`).

### Run results

`netlab_model.attach` turns the result into an answer with one `TimeStudy` per
study and one `TimeRunResult` per run. Its rows are defined in [Time
answers](https://github.com/networmix/NetLab-Model/blob/v0.5.0/docs/results.md#time-answers)
of NetLab-Model. This section describes how Sim measures them.

`context` identifies a run by question and case, and where they apply by the
name of the study, the number of the drawn `occurrence`, the `control` mark or
the single `task`. `run` holds the status, the requested horizon, the covered
interval and the units.

`loss` integrates the shortfall of each source–destination pair over time, in
rate × time units. `downtime` is the time during which a demand as a whole
received less than it offered, with [excused traffic](#traffic-accounting)
excluded. `peak` gives the highest utilization and every direction that reached
it at the first instant it occurred. If no direction had capacity during
coverage, `TimeRunResult.peak` is `None` and the answers file omits `peak`.

`events` lists the changes in the order in which they took effect, each with its
cause and the resulting change in failed and drained elements. The hard and soft
drains given there are the targets in force; an empty set means that the last
drain has ended. The metric changes follow from the domain's `drain` and are not
repeated. A scheduled outage is recorded with its whole interval: for an outage
`cut` of the link `B-D` from 20 to 90, both `outage_start` and `outage_end` have

```text
{cause: {failure: cut, effect: down, element: {link: B-D}}, interval: [20, 90]}
```

An outage that starts at zero has such an event too, and NetLab-Model also lists
it among the causes of every run's case, that of the control run included.

The `cause` of a `failed` or `repaired` event says where the failure comes from:
`{kind: case, failure: cut}` for the failure case of the run, `{kind: process}`
for a random failure, and `{kind: value, failure: bad}` for a failure that
follows an installed value. The `element` of the event names what failed.

`health_broken` names the group and the first bounds that it broke. Each row of
`health` gives the `broken` intervals of a group and its `drained` intervals
with the number of the phase, counted from zero. Intervals still open at the end
of coverage are closed there.

`Result.native` holds the loads at the end of coverage, by study and run, as
`((link, from, to), load)` for every direction.

### Coverage and convergence

A run measures the interval from zero up to the horizon, excluding the horizon
itself. A network event at that instant is not recorded. The event table can
end at that instant with `task_never_started` or `task_still_running`. Work that
ends exactly there [counts as done](#the-queue) without a `task_end` event.
Always compare `covered` with the horizon before using a measurement for the
whole period, because a run can stop early:

| Status | Meaning |
| --- | --- |
| `converged` | The network has settled, as described below |
| `deadline_exceeded` | The whole horizon is covered, but the network had not settled, or not for long enough |
| `incomplete_baseline` | The network did not settle before time zero. Nothing is covered |
| `budget_exceeded` | The next event would have exceeded `event_budget`. Coverage ends before the instant that could not be completed, which can be zero |
| `gate_refused` | A question of a gate was refused |
| `disputed` | Nothing decided which of several competing tasks goes first |

A run converges if nothing changes for the `quiet_time` of the question before
the horizon and no routing work is pending there. The quiet interval starts at
the last change of forwarding or the last event, or at zero if there was none,
and has to be longer than zero. Without a `quiet_time` any such interval is
enough. Steps in demand, notices and table captures do not interrupt it, while
the return of an idle backup link does, although forwarding stays the same. A
run whose last change is at 50 ms of a 100 ms horizon is stable from 50 ms with
`quiet_time: 50` and does not converge with `quiet_time: 51`. In `convergence`,
`stable_from` is the start of the quiet interval and `last_fib_update` the time of
the last FIB change.

Before time zero, Sim calculates the settled network in up to
`baseline_iterations` passes, 20 by default. BGP, Open/R and tunnel controllers
then run for 3600 s before zero. `event_budget` limits the number of simulated
events from time zero on, those at zero included. It is a non-negative integer
or `None`, the default, for no limit. Timers and messages that were cancelled
before their time do not count, and a budget that is used up does not shorten a
run in which nothing more happens.

### Numbers and forwarding captures

Amounts and times are exact: whole numbers are returned as `int`, others as
`Fraction`. A decimal number in the model means the value as written. A Python
`float` passed to `Outputs`, such as a capture offset, keeps its exact binary
value, so use a `Fraction` for a decimal offset. When the amount of a demand is
drawn, the draw holds for the whole run and its outages, unless the demand has a
[`redraw`](#demand-over-time) that replaces it from time to time. A capture uses
the offers in force at its instant.

`Outputs(delivery=True)` records the offered, delivered and excused rates and
the [loss by cause](#direction-load-series) of each demand leaf. A row spans
the entire interval for which these readings stay the same.

`Outputs(fullest=True)` records the direction with the greatest share of its
capacity in use, for each interval in which that reading stays the same. A row
of `TimeRunResult.fullest` has the `direction`, its `load` and `capacity`, and
`ties`, the number of other directions with the same share. The first in address
order stands for them. A row has none of these while no direction has any
capacity. This does not need the load series of the links.

`Outputs(tables_at=(0, 60))` records the installed forwarding tables at these
offsets in model time units, after all events of that instant. Offsets must be
distinct, not negative and less than the horizon, and each is an `int`, a finite
`float` or a `Fraction`. `TimeRunResult.tables_at` has one entry per offset, in
the order given, with the `instant` and either the name of a `table` in
`TimeStudy.records` or a `reason` why there is none. It is `None` if no capture
was requested.

A record contains the next hops and weights of every router, the offers in whole
units and the failed and soft-drained elements. Some states cannot be expressed
in this form, and the run then keeps its measurements and gives one of these
reasons:

| Reason | State of the network |
| --- | --- |
| `loop` | The installed tables contain a loop |
| `unsupported_capture_action` | There is a hard drain, a link that has lost some of its circuits, a capacity changed by a campaign, or a mesh |
| `capture_has_delivery_only_drop` | An element drops traffic |
| `local_detection_pending` | A router with `local_repair` has not yet detected a failed port |
| `expanded_wire_capture_condition` | A failed link is one of several made by the same record |
| `no_forwarding` | The question has no demands left, or the model has no routing domain |

An offset outside coverage gets the reason for which the run stopped.

To replay a record as a static question, pass
`netlab_model.build_results({"results": {"snapshot": record}})` to
`netlab_model.ask` as `results=`, write `snapshot` in the `forwarding.table` of
a placement question and solve it with NetGraph. The replay uses the recorded
offers and the link capacities of the original model.

### Steps of the recovery

`Outputs(recovery=True)` records in `run.recovery` how the forwarding of every
router changed and the steps that led to each change, for example the detection
of a failure, a routing message, a route calculation and the installation of the
new table.

| Field | Content |
| --- | --- |
| `initial` | The `routes` of each `node` at time zero |
| `changes` | At an `instant`, the `routes` of a `node` that changed and the `event` that caused it. `step` is the recorded step that ended with the change, if there is one |
| `steps` | The `kind` of the step, its `node`, `start` and `end`, and the `event` that caused it. `after` is the step that it followed at once, and `joined` lists others whose result it also used; both are left out if there are none. A message has its receiver in `to`. A detection has its `link`, and `to` names the far end only if the link joins several pairs of nodes, as `up` does in the [BGP example](#bgp-in-a-model) |

`event`, `step`, `after` and `joined` are positions in the events and steps of
the run, counted from 0. If several events can be the cause, `cause: unknown`
stands in place of `event`. A step has one of these kinds:

| Kind | Time between |
| --- | --- |
| `detection` | The change of a port and its detection by the router |
| `spf`, `bgp_decision` | The news of a change at a router and its new routes |
| `fib_update` | The new routes and their installation in the forwarding table |
| `flooding`, `bgp_update`, `hello`, `session` | The sending of a message and its arrival: Open/R link state, a BGP UPDATE, a neighbour probe, the opening of a session |
| `link_down`, `discovery`, `adjacency`, `route_delete` | The start and the end of the [Open/R timer](#openr-in-a-model) with this purpose |

The tables include routes for local delivery and the ability to end a tunnel,
which a router loses and gets back with its table. A repair can restore traffic
over a route that never changed, and then no change of forwarding follows it.

To find the cause of a step, Sim follows the transitions of each link and
router. If outages overlap, an element can be in the same state before and after
one of them starts or ends, and that event then causes no step. If several
events report the same transition, the first one counts. The loss of a port
keeps the event that caused it, also when the router observes the same loss
again; a router that returns while its link is down observes the loss at its own
restart. A `drop` failure does not change the port and starts no detection.
Under Open/R a neighbour can be discovered by a timer that was already running,
so a later step can have an `unknown` cause although the event that repaired the
port is known.

Tunnels are read from the policies in the FIB of their head, so a tunnel that
the controller has withdrawn stays in the record while the head can still use
it, also on a router that is down. A change that comes from the controller has,
in place of `event` and `step`, the field `controller` with the number of the
cycle, the time of its `read`, the time at which its answer was `ready`, and the
first and last of the `events` that were new to it. A head can take an answer
into a table that it is already writing, so less than `fib_update_time` can pass
between `ready` and the installation. If a newer answer replaces one that was
still to be installed, the change names the newer cycle, and the first event can
come from the earlier one.

A path of more than six links is [installed in
parts](#tunnels-and-their-controller). The record names the part that each
intermediate router has to continue, and a router lists a part as its own only
while both the binding SID and the segment list behind it are installed. After
an outage its links can therefore work again before the part does.

### Direction load series

`Outputs(loads=("A-C",))` records the load, capacity and loss of both directions
of the listed links over time, and `Outputs(loads=True)` those of every link.
Write the exact address of a link, with the index of a counted member. An empty
tuple, a repeated address and one that matches no link or several are refused.

After `netlab_model.attach`, `study.scopes` lists the recorded directions, and
`loads` of each run holds the series. `series.directions[i]` belongs to
`roster.directions[i]` and consists of intervals with `start`, `end`, `value`,
the traffic carried, and `capacity`, the capacity available. Neighbouring
intervals with equal values are merged. A hard drain or a drop can leave
capacity available while the traffic is zero. `series.loop_intervals` gives the
times at which any demand lost traffic to a loop, also outside the selected
links.

`series.loss` gives rates of loss by place, cause and priority. The place is one
of three: `out`, the direction at its sender; `in_`, the direction at its
receiver; or `at`, the router where lost traffic originated.

| Cause | Meaning | Place |
| --- | --- | --- |
| `capacity` | The direction was full | `out` |
| `down` | A route or a tunnel still used a failed port or element | `out` |
| `drop` | A link or a router dropped the traffic | `out` for a link, otherwise the router |
| `hard_drain` | A hard drain left no next hop | the router |
| `no_route` | The router had no route, no tunnel installed for the demand, or not the next part of a tunnel | the router |
| `loop` | The traffic returned to a router it had passed | `in_` |

Loss at a router is attributed to `at` for traffic that starts there, and to
`in_` of the respective directions for traffic that arrives. For example, if A→B
can carry 100 Gb/s of an offered 130 Gb/s for 10 seconds and all of the loss has
priority 1, the row for direction 0 in the answers document is

```json
{"out": 0, "cause": "capacity", "priority": 1, "intervals": [[0, 10, 30]]}
```

The rate times the duration is 300 Gbit, or 37.5 GB. Losses `out` and `in_` are
recorded for the selected directions, and `at` for all routers. Within coverage,
a missing row or interval for one of these means zero, while nothing is known
about other directions.

Sim estimates the size of the recorded directions and series of a question as
compact JSON and rounds this estimate up. If it exceeds 16 MiB, all studies of
the question omit `scopes` and `loads`, and `load_size_limit` of the answer
gives the limit and the run that exceeded it. The other results are not
affected.

### Standalone command

`netlab-sim run MODEL` answers the time questions of a model file and writes one
answers document.

| Option | Effect |
| --- | --- |
| `--question NAME` | Answer this question; can be repeated. Without it, all questions of the model are selected |
| `--library FILE` | Load a model library; can be repeated |
| `-r FILE`, `--results FILE` | Write the answers to this file instead of `<model_stem>.answers.json` in the current directory. `-` writes them to stdout |
| `--no-results` | Run and check the questions without writing a document. Cannot be combined with `-r` |

The command refuses questions of other types and those that need a callback: for
the static questions of a gate that is in force, or for tunnel meshes. Use
`netlab run` of NetLab for them. `netlab_model.read_answers` reads the document
without the model.

The document is written only if every selected question has been answered. A run
with `incomplete_baseline` fails the whole selection, also with `--no-results`,
and the command names the question on stderr. Runs that stopped early for
another reason are written with the interval they covered. An existing file is
replaced in one step and keeps its permissions; if the command fails or is
interrupted, the old file stays as it was. In rare cases an interruption can
leave a hidden `.tmp` file beside it.

The exit status is 0 on success, 1 if a question is refused, a run fails or the
answers cannot be written, 2 for invalid arguments and 130 after an
interruption.

## Native protocol agents

Inside the simulator, routing protocols are agents that run on each router and
exchange messages over the simulated links. Model questions create and configure
them automatically. This section is for those who use the agents directly in
tests or experiments. The modules have names that start with an underscore and
may change without notice. All times are in seconds, and exact rational values
stay exact.

`Network.add_agent` adds an agent to a router. An agent runs again when the
programming status of its routes changes or when a next hop that it tracks stays
unreachable for another reason; `route_results=False` in its `AgentConfig` turns
this off.

Return a frozen `AgentOutput` with immutable state and fields, including the
payloads of messages and datagrams. Sim checks the whole output when the
callback returns and rejects it before applying any part if it contains
mutable data.

On a link created with `add_link` or `add_p2p`, `delay` applies from the first
endpoint to the second, and `delay_back`, if given, in the other direction.
`Link.configure(delay=...)` sets both unless `delay_back` is given as well. A
message over a routed session takes the sum of the delays along its path plus
the processing delay of the sender.

`igp=False` leaves a port out of shortest-path routing. Only standalone Ethernet
ports accept it. Agents can still form an adjacency over it, and an explicit
route can use it.

### Installing routes from agents

When a port changes, the router normally installs a new table after its
`fib_update_time`. If only routes of agents depend on the port, it first waits
for the agents that are due to run at that moment, so that their new routes are
part of the same table. Agents scheduled later do not prolong the wait, and
removing an agent ends its part of it. An agent that needs several runs for one
calculation sets `AgentOutput.table_pending=True` until the last of them. A new
table from any source starts the installation, or joins one that has already
started. A route calculation of the IGP that changes nothing does not end the
wait.

The router does not wait if a static or other route depends on the port, also as
a recursive next hop or an unused backup, if the port has an address of its own,
or if the router has an SR policy that it validates. Changes to the SRv6
settings of a router can also start an installation.

### Open/R

`OpenRAgent(OpenRConfig(loopback, ports))` from `netlab_sim._agents` runs the
profile described under [Open/R in a model](#openr-in-a-model). `loopback` is
the unique IPv4 address of the router as an integer, and `ports` the names of
its unnumbered point-to-point Ethernet ports. Each port needs a positive metric
and must take part in the IGP, and each link needs a positive delay. To drain a
port, change its metric on the interface. With tunnels, `second_loopback` gives
a second address that is advertised together with the first.

### BGP

`BgpAgent(BgpConfig(asn, loopback, ports, mesh))` from `netlab_sim._agents`
makes a router a BGP speaker that follows the rules under [BGP in a
model](#bgp-in-a-model). Every router needs one, and every link a positive
delay.

- `loopback` is the IPv4 address of the router as an integer. It is advertised
  as a /32.
- `ports` lists the Ethernet ports to routers of other ASes, each with one
  session. Create them with `igp=False`.
- `mesh` lists the loopbacks of the other routers of the same AS. Sessions to
  them need an IGP or other routes with a cost.
- `decision_delay` is the time from noticing a change to the new table and the
  updates that report it. It is zero by default.
- `active_ports` limits the external ports on which this router opens sessions.
  By default both peers try.
- `own_only` announces to external peers only paths that are empty before the
  router adds its number. By default it announces the first of the best paths to
  each prefix.
- `allowas_in` is how many times a path may contain the router's own AS number.
  With 0, the default, the router ignores every such path.
- `drain_asn` is the number that lengthens the paths of a drained router inside
  its AS. No router may have it as its AS number.

For an internal path, the agent follows the selected /32 route to the next hop
from `shortest_paths` or Open/R. If a static route, a route of another client or
an SR policy is preferred, ordinary recursive resolution applies. A default
route alone does not make a next hop reachable.

To drain a router, set `as_path_prepend` with `Device.configure`, and also
`drain_metric` if the IGP should avoid it. To drain a link, set
`as_path_prepend` with `Interface.configure` on the ports at both ends.

### Shared BGP rules

`netlab_sim.bgp` holds the rules that the agent shares with NetGraph, which
computes settled routes without a clock. It needs no model and no events. The
caller handles reachability, sessions and withdrawals.

A `Path(as_path=(), local_pref=100, next_hop=None)` has a tuple of AS numbers. An
internal next hop is the loopback of a router. A path from an external peer uses
the port to that peer, and its `next_hop` is `None`.

- `select(candidates, asn, drain_asn, multipath, allowas_in=0)` takes (peer key,
  path, IGP cost) triples in the order of the peers, only for reachable paths and
  with a cost of zero for a port. It returns the best (peer key, path) pairs by the
  order under [choice of a path](#bgp-in-a-model) (RFC 4271, section 9.1), and
  the one to advertise comes first. With `multipath` off it returns only that
  one. A path with `asn` more than `allowas_in` times is left out.
- `announce(path, asn, drain_asn, extra, internal, own_only=False)` gives the path
  that a peer receives, or `None` if it gets none (RFC 4271, sections 5.1.2 and
  9.2). `internal` is the loopback of the sender for an internal peer and `None`
  for an external one, and `extra` the number of copies that a drain adds. With
  `own_only` an external peer gets a path only if it was empty at the sender.
- `highest_averages(units, weights)` divides whole units. Each unit goes to the
  largest weight divided by one more than what that weight already has, and on a
  tie to the first in the list.
- `ordered_hops(legs)` puts (peer, port, value) triples in the order in which a
  router deals out its units. `route_order` does the same for the paths of a
  tunnel head, and `entry_order` for the entries that carry one demand over a full
  link.
- `loss_groups(full, capacity, walks, unordered=())` puts full link directions in
  the order in which traffic meets them. Directions that lose traffic for each
  other form one group and need [rounds](#traffic-accounting). `walks` has a
  `Walk` for each leaf, whose `Step` records say how many units each forwarding
  state sends over which direction. `unordered` lists the directions of leaves
  for which this order is not known.
- `components_of(nodes, succ)` gives the strongly connected components of a graph,
  the last ones along its edges first. It finds the parts of a walk in which the
  same traffic can meet again.
- `tunnel_pairs(part, external, endpoints)` lists the (mesh, head, tail) groups
  for which a controller gets an offer, including those that carry nothing.
  `part` names the connected part of its AS that each router is in, as
  `BgpPlan.part` of NetLab-Model does. No LSP runs between two parts, even if
  both have the same AS number.

### SR policy groups

A controller that calculates strict paths installs them as SR policies:

- `SrPolicy(validate=False)` installs every segment list that can be encoded.
  The head does not check the SIDs and does not learn of a failure further along
  the path. The lists stay in the order written until the owner replaces the
  policy, and the first one wins an exact tie in the split.
- `device.policy_client(client).sync(policies)` replaces everything that the
  client owns on the device by the given policies. The change takes effect as a
  whole after `fib_update_time`.
- With `local_repair`, the head leaves out the lists whose first port it has
  detected as down and keeps the weights of the others. If none is left, it uses
  all of them, and the traffic is lost on their ports.
- `Nexthop(policy=PolicyByClass(endpoint, ((dscp, color), ...)))` is a route
  that uses one policy per class (RFC 9256, section 8.6). The route is found
  first, and the DSCP then selects the policy. Traffic with another DSCP is
  dropped as `POLICY_DOWN`. A `SteeringRule`, in contrast, matches before the
  route lookup.
- `add_local_sid(END_X, persistent=True)` stays installed while its port is
  down, so that the loss is recorded on that link.
- `add_local_sid(END_B6_ENCAPS_RED, policy=(color, endpoint))` applies a policy
  of the same device to a packet that is already encapsulated (RFC 8986, section
  4.14). Use it to continue a path that does not fit into one list.

### Forwarding on connected subnets

A router forwards to a directly connected subnet only if the peer on that link
owns the address, and otherwise drops the packet. It does not forward to the
network and broadcast addresses of IPv4 prefixes shorter than /31. The addresses
of interfaces and static host routes that have only `receive` next hops are
local destinations. An address shared by several routers stays reachable while
any of them is enabled.

### Limits

Recursive static routes are resolved to a depth of eight prefixes by default. If
they form dense cycles, the number of searches can grow exponentially with that
depth, because each path excludes different routes, and it can be large even at
the default.

## Installed wheel checks

After the [development setup](../README.md#development), install the build tools
and NetGraph in the same environment and run the script from the root of the
repository. NetGraph requires NetLab-Sim and is released after it, so before a
release install NetGraph from its own checkout:

```bash
venv/bin/python -m pip install 'setuptools>=77' wheel 'ngraph>=0.30.0,<0.31'
bash .superset/check-model-adapter.sh
```

It builds a wheel of the checkout without downloading anything, installs it in a
temporary directory and runs against it the tests of attachment, answers files
and the replay of recorded tables. A skipped test counts as a failure. NetGraph
is needed only for the replay.
