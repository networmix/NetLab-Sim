# Reference

NetLab-Sim runs time questions bound by NetLab-Model.

## Native protocol agents

Agent run delays, processing delays and timers accept exact rational seconds.
With a rational clock and rational durations, wakes and message deliveries
retain their exact times.

On a link created with `add_link` or `add_p2p`, `delay` applies from the
first endpoint to the second. Set `delay_back` to give the reverse direction
a different delay. On an existing link, `Link.configure(delay=...)` sets
both directions. Set `delay_back` to override the direction from the second
endpoint in `Link.endpoints` to the first. Messages over a routed session
take the sum of the delays in the sending direction along the path plus the
sender's processing delay.

An Ethernet port with `igp=False` is excluded from shortest-path routing.
Agents can still form a direct adjacency on that port and an explicit route
can send traffic through it. Only standalone Ethernet ports accept `igp=False`.

When a port change affects only routes supplied by agents, the router waits
while an agent run is scheduled on it. A new table opens the FIB installation
window. Without one, the window opens once every agent run that was due at the
port change has finished or its agent has been removed. Runs scheduled later
do not extend the wait. An agent that finishes its calculation on a timer
sets `AgentOutput.table_pending=True` through the intervening runs. Its
first output with that flag clear ends its part of the wait. An IGP run that leaves the table unchanged keeps the
wait in place. The ready port change opens the
window immediately if no agent run is scheduled, if a static or other route
depends on the port (including recursive next hops and unused backups), if
the port has its own address, or if the router has an SR policy that it
validates. A table from any source joins an open window. Changes to SRv6
resolver settings can also open a window.

An agent runs again when the programming status of its routes changes, or when
a next hop that it tracks stays unreachable for another reason. Set
`route_results=False` in its `AgentConfig` if neither should start a run.

### Open/R

Add `OpenRAgent(OpenRConfig(loopback, ports))` from `netlab_sim._agents` to
each router. Use its unique IPv4 loopback as an integer and the names of
its unnumbered point-to-point Ethernet ports as a tuple. Each port needs a
positive metric, IGP enabled and a positive link delay. Set the metric on
the interface when draining a port. Configuration times are in seconds.
The [model profile](#openr-in-a-model) uses the same agent.

### BGP

`BgpAgent(BgpConfig(asn, loopback, ports, mesh))` makes a router a BGP
speaker. Both classes are in `netlab_sim._agents`. Add one agent to every
router with `Network.add_agent`:

- `loopback` is the router's own IPv4 address as an integer. The router
  advertises it as a /32.
- `ports` lists the Ethernet ports to routers of other ASes. A session runs
  over each. Create these ports with `igp=False`.
- `mesh` lists the loopbacks of the other routers of the same AS. Sessions
  between them need an IGP or other routes with a cost.
- `decision_delay` is the time from noticing a change to a new table and the
  UPDATEs that report it. BGP++ batches changes for 200 ms by default
  before path selection and programming. Set the delay explicitly in a
  model. Every link needs a positive delay.

For a remote next hop, BGP tracks reachability and cost through the
selected IPv4 /32 route from `shortest_paths` or Open/R. This applies to
direct IGP routes to each advertised loopback. With tunnels, set
`second_loopback` on `OpenRConfig` to a distinct IPv4 address. Open/R
advertises both addresses together. A preferred static route, another client's route
or an SR policy uses ordinary next-hop resolution. A default route alone
cannot qualify a BGP next hop. A directly connected external peer follows
the local port as soon as the router detects the failure. With
`shortest_paths`, an internal port and its new IGP table become ready
together. An external Ethernet port (`igp=False`) does not wait for that
calculation. A FIB update already due at 100 ms accounts for a direct
peer lost at 80 ms, even if SPF runs at 110 ms. The BGP decision timer
and the time to install a table still apply.

A router prefers higher LOCAL_PREF, then a shorter AS path, then an external
path, then the nearest next hop. A path that contains the router's own AS is
not used. With `multipath` (the default) traffic uses every path that is still
equal, even through different ASes. Otherwise it uses one BGP path, over all
equal IGP paths to its next hop.

Only the best path is advertised, and a path from an internal peer never goes
to another internal peer. Paths without `drain_asn` go before equal paths with
it. Then the AS paths are compared number by number from left to right, with
`drain_asn` as the largest number. If they are the same, the path from the peer
that `ports` and `mesh` list first is the best.

A session ends when the router notices that its port went down, even if the
port is up again when the router acts. The peer gets a Cease as soon as the
port is up, and a new session starts with the whole table. Without a path to
the peer, a session and its messages wait for one. A router that was off for
so short a time that no peer noticed keeps its other sessions. Once it is back
it handles the messages that were waiting.

To drain a router, set `as_path_prepend` with `Device.configure`. External
peers then see its AS number that many extra times. Internal peers see
`drain_asn` in front of every external path. The router's own choice does not
change. Set `drain_metric` too if the IGP should avoid the router. `drain_asn`
must not be the AS number of any router. To drain a link, set `as_path_prepend` on the ports
at both ends with `Interface.configure`.

There is no routing policy: every path is accepted and passed on, so any AS
carries transit traffic. There are no hold, connect-retry or advertisement
timers. MED, ORIGIN, communities, route reflection and IPv6 prefixes are not
modelled.

Both peers listen and try to open a missing BGP session. The first successful
handshake cancels the opposing attempt. Even if both complete at the same
time, the peers see one session at that instant. This models the effect of
collision resolution (RFC 4271 §6.8) without a separate OPEN exchange.
An external attempt takes one forward path delay. An internal attempt waits
for paths between the loopbacks in both directions, then takes the longer
of their delays. The native `BgpConfig.active_ports` option restricts local
external attempts to the listed ports. Model questions leave both ends active.
Once open, each direction carries updates with its own delay.

### SR policy groups

A controller that computes strict paths installs them as SR policies:

- `SrPolicy(validate=False)` installs every segment list that can be encoded.
  The head checks no SID and does not learn of a failure further along the
  path. The lists stay until the owner replaces the policy, in the order
  written: the first of them wins an exact tie in the split.
- `device.policy_client(client).sync(policies)` makes the given policies all
  that the client owns on the device. They change together when the device's
  `fib_update_time` has passed.
- With `local_repair`, the head leaves out a list whose first port it has
  detected down and keeps the weights of the others. If no list is left, it
  uses all of them and the traffic is lost on their ports.
- `Nexthop(policy=PolicyByClass(endpoint, ((dscp, color), ...)))` is a route
  through one policy per class (RFC 9256 section 8.6). The route is found
  first, then the DSCP picks the policy. Another DSCP is dropped as
  `POLICY_DOWN`. A `SteeringRule` matches before the route lookup.
- `add_local_sid(END_X, persistent=True)` stays installed while its port is
  down, so the loss is recorded on that link.
- `add_local_sid(END_B6_ENCAPS_RED, policy=(color, endpoint))` applies a
  policy of the same device to a packet that is already encapsulated (RFC 8986
  section 4.14). Use it to continue a path that one list cannot hold.

## Model time questions

Install `netlab-sim[model]`, which requires `netlab-model>=0.5.0,<0.6`.
The [worked example](../README.md#answer-a-time-question) includes a complete
model and shows how to ask a question, run it and attach the answer.

`run` accepts a bound `loss_over_time` request. It starts every run on the
settled model, then applies the starting case, outages and process faults on
a shared clock. NetLab-Model draws each occurrence's process faults from the
seed written on the question. Sim takes no seed of its own. It uses the
model's rates and a positive, explicit `units.resolution` to count whole
units. A link's available capacity rounds down to whole units. At resolution
1, a capacity of 2.5 carries 2. A positive capacity below one unit,
including what a partial circuit cut leaves of a link, is refused at that
link's `capacity` with the rule `range`. Sim schedules timers in rational
seconds and converts back to model units.

When work finishes and another fault starts at the same instant, the
calendar records both events. It applies their combined effect to the
network before checking health and admitting more work. For example, if
a circuit fails just as its maintenance ends, it stays down throughout.

Set `detection_time` on reporting nodes, `spf_delay` on the routing domain
and `fib_update_time` on routers that install new forwarding tables.
Changes learned while a shortest-path calculation is pending join that
calculation. A newer ready table replaces a pending one without moving its
installation deadline. Set `local_repair` explicitly when a failure can
affect an installed multipath group.

When a router stops, each neighbour reports the loss after its own
`detection_time`. A report on one link leaves the others unchanged.
On restart after a reported outage the router samples its ports before
starting its agents. A pause that no peer noticed preserves pending detection.

With either IGP, a port failure changes forwarding immediately on
detection. Only the IGP replaces or withdraws its route. Open/R keeps
the route visible to BGP through `route_delete_delay`. A change in port
availability alone starts no installation window for this route. If the
port returns at 1000 ms and Open/R withdraws the route at 1031 ms,
a 50 ms installation window puts the withdrawal in effect at 1081 ms
when no other update is pending. A replacement
IGP route updates recursive BGP forwarding in the same installation
window, even if the next BGP decision is later. A change of equal-cost
members alone needs no BGP decision. Neighbour rediscovery for forwarding
over a retained route is not modelled, so traffic resumes when the port returns.

Without local repair, traffic assigned to a failed member is lost.
Hard drains exclude next hops first. With `local_repair` enabled, the
sending router checks the remaining installed next hops each time it
forwards traffic. If it detects one or more failures and at least one
member remains locally usable, the router immediately selects only usable
members and preserves their relative weights. Local repair does not rewrite
the installed table.

If the router detects the loss of the last usable member, it selects from
all installed members except those excluded by hard drains, with their
original weights. The same rule applies if all members fail together.
Traffic sent to down interfaces is dropped. If hard drains exclude every
member, there is no next hop to select.

For example, suppose two of three links fail. Once the router detects both
failures, it uses only the third link. If it detects the third failure
before a new table is installed, all three links appear in the forwarding
capture again, but none carries traffic.

NetLab-Model resolves the effects of active causes.
A carrier-up drop keeps routing up. Use a `health` policy with
`min_passing` to withdraw a target that cannot pass traffic. A continuous
violation keeps one deadline even across a change from down to drop.
Shortest-path
calculation uses the routing domain's timer regardless of failure groups
on the same routers. Sim uses the offer that NetLab-Model allocates to
each leaf (a single source–destination pair in a demand expansion).
Demands that NetLab-Model discards as `self_pair` or `filtered` use no
forwarding capacity and have no delivery or loss rows. They have zero
downtime for the covered period. A question with only discarded demands
still returns a time result and marks covered capture offsets
`no_forwarding`.

### Open/R in a model

In a domain with BGP, write the following to route between loopbacks within
each AS.

```yaml
domains:
  backbone:
    nodes: '**'
    spf_delay: 10
    decision_delay: 10
    forwarding: {routing: bgp, igp: open_r, admission: none}
```

For Open/R alone use `forwarding: {routing: open_r, admission: none}`.
Omit `decision_delay` and the AS numbers. Give each link a positive
`delay` in both directions and capacity in both directions. Each router
has one IPv4 loopback (two with tunnels) and learns routes from its own
link-state database. Both ends must advertise each other on matching
ports. The cost is the larger of the two advertised metrics. A soft drain
adds the domain's numeric increment on the sending side before comparison.
Node and port increments add up. Under BGP also set `as_path_prepend`.

Time questions start from a settled network as for BGP. Each domain timer
below uses model time units. The table shows defaults in milliseconds.

| Domain field | Default (ms) | Effect |
| --- | ---: | --- |
| `link_down_delay`, `link_up_delay` | 1, 100 | Time to pass a detected loss or return to discovery |
| `linkflap_initial_backoff`, `linkflap_max_backoff` | 60000, 300000 | An up-to-down transition starts the penalty. Another within the maximum doubles it up to that limit. Starting with a port down adds no penalty. Use zero for both to disable. |
| `fastinit_hello_time`, `hello_time` | 500, 20000 | First probe after a port becomes eligible, then retry at the fast interval for six intervals and at the normal interval after that |
| `hold_time` | 30000 | Neighbour lifetime since the last heartbeat. Heartbeats use one third of the smaller hold time. |
| `adjacency_delay` | 1000 | Batch new adjacencies and metric edits, including soft drains. Reverting a metric keeps the first deadline. Losing any established neighbour publishes immediately and cancels the timer, even if that neighbour was still waiting for its first publication. |
| `spf_delay`, `debounce_max` | required, 250 | Wait from a topology change to SPF. Each further batch of updates while waiting doubles the delay and starts it again. At the maximum (at least the initial delay) the deadline stays fixed. Zero initial delay means immediate SPF. |
| `route_delete_delay` | 1000 | Keep an unreachable route until this delay expires. A replacement cancels deletion. |

For example, S sends 80 Gb/s to D directly (cost 1), with a spare path
through A (cost 2 on each link). Link delays are 1 ms. The direct link
fails at zero. Both ends notice at 20 ms and publish at 21. D's publication
reaches S through A at 23. With `spf_delay: 10`, this moves the SPF deadline
from 31 to 43. With `fib_update_time: 50`, S switches at 93 and loses
7440 Gb/s·ms. A horizon ending while an update or a deletion is pending
does not count as convergence.

This deterministic single-area profile follows
[Open/R 81dae4c](https://github.com/facebook/openr/tree/81dae4ca2/openr).
It starts undrained with static costs. It uses reflected hellos without
jitter. Each router opens its own reliable session to each neighbour,
exchanges databases on connection and sends versioned updates on that
session. It uses the first Spark adjacency to come up and keeps it until
that adjacency goes down. It then uses a remaining adjacency, if any.
Port order breaks ties among simultaneous arrivals or several survivors.
The two clients can use different links when one end detects a failure
first. An incoming session does not determine the local client's port.

Publication time includes propagation over each link. A settled model starts
heartbeat clocks at zero. One agent run processes simultaneous deliveries
as one batch. Setting the link penalty or SPF time to zero is a
simulation option. A data-only `drop` still passes protocol traffic. A long carrier
delay can let a heartbeat expire first. A router returning after a reported
outage starts a fresh generation. A port that went down while the router
was off starts down, without another detection interval or a local flap
penalty. Its neighbours retain their port penalties. A short outage that
no peer reported preserves the router's state and detection delays.
There is no graceful restart, separate initialization barrier, TTL refresh,
rate limiting, programming failure, RTT measurement or wire encoding.

### BGP in a model

With `routing: bgp` every router of the domain runs the [BGP agent](#bgp).
NetLab-Model derives the sessions: one over each link between two ASes, and a
full mesh between the loopbacks of each AS. The IGP runs only on links inside
an AS. The domain needs `decision_delay`, and `spf_delay` if it has such links.
An UPDATE takes the link's `delay` in the direction it is sent. Traffic does not
wait for it.

This fabric has one AS per leaf and one for both spines:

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

`cut` loses 40 Gb/s for 91 ms, 3640 Gb/s·ms. S1 notices the cut at 20, decides
at 30 and has a new table without a route to L1 at 80. Its withdrawal reaches L2
at 31. L2 decides at 41 and installs at 91. Until then it sends half of the
traffic to S1, where it is lost as `down` until 80 and as `no_route` after that.
`drained` loses nothing: L2 has moved to S2 before S1 goes off.

BGP opens its sessions and settles in the 3600 s before time zero, separately
for every run. If a decision, an installation or a message is still pending at
zero, the run reports `incomplete_baseline`. These events do not count towards
`event_budget`. After zero the run converges only when no message is on its way.

A router that comes back after a neighbour noticed its failure starts with empty
BGP and forwarding tables. If no neighbour noticed, it keeps both. A drain
lengthens paths by `as_path_prepend` copies. Drains of a router and of its link
add up.

### Tunnels and their controller

The demands of a `centralized_te` mesh take strict SR tunnels that a controller
installs. Pass `run` the controller, a callback:

```python
def controller(request: ControllerRequest) -> Sequence[netlab_model.Tunnel]: ...

result = run(request, controller=controller)
```

`netlab run` supplies one that places the tunnels with NetGraph. Sim itself
computes no paths. A question whose demands use no mesh takes no notice of the
argument, and a question with meshes and no controller is refused.

**What the controller gets.** `ControllerRequest` has the number of the read
(`cycle`), its `time`, the `topology` and the `offers`. With `shortest_paths` the topology
includes the internal links that neither end has detected down, with the metric
each end advertises. Both IGPs use current capacity. An offer is
what a head sends into a mesh toward a tail at that instant, lost traffic
included. A group without traffic has an offer of 0 and still gets tunnels. The
callback is not called again until the topology or an offer changes. It returns
strict paths over the given links, at most one tunnel per path.

With Open/R the controller can reach every enabled router in the domain,
even across a data-plane partition. At each read it combines their databases.
For each origin it takes the newest whole publication, including one with no
edges. Only matching advertisements at both ends make a link. Both directions
cost the larger metric, including soft drain increments. A read can precede
publication or precede SPF. The snapshot lasts until the next read.

If every router is off the snapshot is empty. A disabled router contributes
no database. Its last publication may survive in enabled routers until
superseded or the last copy disappears. This profile has no TTL expiry.
A neighbour's withdrawal alone removes their link. An empty database on
restart contributes nothing. A stale copy cannot displace a newer one.
The version compares restart generation first and then sequence, so the first
local publication after a restart beats the old generation. As in KvStore,
ties compare origin then value. Here each key has one writer, values compare
by the ordered edges then the second loopback, and there are no TTL updates.

Losing a tunnel at its head leaves
the route to the second loopback in place. Like the first, that route waits
`route_delete_delay` for removal when SPF finds no replacement.

**When tunnels change.** The first read comes `controller_phase` after zero and
the next ones every `controller_period`. The phase is a whole period for
`worst`, the default, half a period for `mean`, or the time written. The run
records it with the word as `controller.mode`. Routers get their groups
`controller_delay` after the read. Each one forwards by them when its own
`fib_update_time` has passed, whatever the others still have to install, and
replaces all its groups at once. Groups of a later cycle take the place of
those that wait to be installed, in the same table at the same time. Before
zero the controller reads until its tunnels no longer change. If they still do,
the run is `incomplete_baseline`.

**Which tunnels a flow takes.** Every router has a second loopback in the IGP.
Under BGP the prefixes of meshed demands have it as their next hop, and other
prefixes the first one. A router finds the route first. Its next hop names the
tail, and the mesh of the demand picks the group. A mesh has groups between
every two routers of an AS that have an external peer or are an end of its
demands. Under `shortest_paths` it has them between the ends of each demand.

**Who notices a failure.**

| Failure | Tunnels |
|---|---|
| Of a link at the head | With `local_repair` the head takes the tunnel out of the group when its port notices. This is forwarding: neither BGP nor the controller takes part |
| Further along | The head does not notice. The share of the tunnel is lost until the controller replaces it |
| Of every tunnel of a group | The class is lost. It does not move to another mesh or to the IGP |
| Of the tail | BGP follows the second loopback through the IGP, never through the tunnels. When the IGP removes the route, BGP takes another exit |
| Of the head | A router that comes back after a neighbour noticed its failure has no groups until the controller's next cycle |

For example, a head sends 40 Gb/s over two tunnels. A link in the middle of one
fails at zero. With a period of 30000 ms, a `controller_delay` of 1000 and a
`fib_update_time` of 50, it loses 20 × 31050 = 621000 Gb/s·ms. Had the link been
the first, with a `detection_time` of 20, it would have lost 20 × 20 = 400.

One segment list holds six links. A longer path goes on by a binding SID of the
router after the sixth link. That router installs its part first and the head
follows, so its new groups take one more `fib_update_time`. Other heads do not
wait. If an SPF run is due at that router, its part comes after the run. A
binding SID is never used again for another path. It stays until no head has it,
installed or on the way.

The run record has `controller: {period, delay, phase, mode}`. A `tunnel_down`
event names each tunnel whose link fails. A `tunnels_installed` event comes
when every router that a cycle changes has its groups, or those of a later
cycle. It has the tunnels that the cycle itself `removed` and `added`. A later
cycle can come first, if it changes only faster routers. A cycle without
changes has no event. A run does not converge while the controller has not yet
read a change. A loss for want of a tunnel is `no_route`.

Time questions check the selected routing modes before asking for controller
or detection times. They support `centralized_te` on a mesh and
`shortest_paths`, `open_r` or `bgp` on its domain. Maintenance with meshes
requires Open/R and supports numeric soft drains. The controller follows
its normal schedule during maintenance. Sim refuses `admission: controlled`,
more than 63 meshes and heads with `switchover: true`. A forwarding capture
reports `unsupported_capture_action`, because a table has no tunnels.

### Run results

Each `TimeRunResult.context` identifies the case and question. A named
study adds `study`. A sampled occurrence adds `occurrence`, and a control
run sets `control`. A task studied alone adds `task`. NetLab-Model writes each
run's source case from the bound request, with the causes active at zero,
their joint consequences, and the exact chance or draw count. The run record
reports the requested horizon, covered interval, status, units, precision and
requested snapshots.

`loss` integrates each leaf's shortfall in rate × time units. `downtime`
adds up the time during which a demand receives less than its unexcused
offer, after summing across the demand's leaves. `peak` retains the largest
utilization and all directions tied when it first occurs. It excludes
directions with zero capacity. If no direction has positive capacity during
coverage, `peak` is `None`. `convergence` distinguishes the last forwarding
table (FIB) update from the start of the final stable interval.

`events` gives the causes and effective transition at each change. Events
for a scheduled outage identify the cause as `{failure, effect, element}` with the outage's authored
interval. For an outage `cut` of link `B-D` from 20 to 90, both
`outage_start` and `outage_end` carry
`{cause: {failure: cut, effect: down, element: {link: B-D}}, interval: [20, 90]}`.
An outage active at zero is an event at zero, and NetLab-Model also lists
its causes in the source case of every run, the control's included. A
`health_broken` event names the affected group and the first violated
bounds. The outage events keep their own intervals even when one health
violation spans several outages.

Add `notice` to a fixed outage to tell the operator when it will start
and end. For example, `{failures: cut, start: 5, end: 9, notice: 3}`
produces an `outage_notice` at 2 for each affected element. Each row
gives the same `element` and inner `cause` as the start event, plus
`start` and, for a repair before the horizon, `end`. The earliest notice
is at zero. With `notice: 0` it immediately precedes the outage in the
same instant. An outage starting at or beyond the horizon has no notice.
The notice wakes the queue. It leaves forwarding and quiet time intact.

`Result.native` holds the last covered interval's carried loads, in study
and run order, as `((link, from, to), load)` pairs for every direction.
A run with no coverage has no such pairs. Optional `delivery` rows give the
offered, delivered and excused rates and the loss rate by cause. A new
interval starts only where the network or its placement changes.

### Coverage and convergence

The horizon is exclusive. An event precisely there contributes no loss,
peak or convergence. Convergence starts at the last forwarding change
or model event within coverage, excluding scheduled changes in demand,
outage notices, table captures and end-of-coverage reports. If neither occurs, the
interval starts at zero. A backup link coming back restarts the interval
even if forwarding stays the same. The interval must have positive
duration and last at least the question's
`quiet_time` (0 when omitted), which the run record repeats. A run whose
last change is at 50 ms of a 100 ms horizon converges at 50 ms under
`quiet_time: 50` and not under `quiet_time: 51`; one whose idle backup link
returns at 8 s of a 10 s horizon does not converge under `quiet_time: 3`.
If routing work is still pending at the horizon, or the final quiet
interval is shorter than `quiet_time`, the run reports `deadline_exceeded`
and keeps the full covered measurements.

`baseline_iterations` bounds the clock-free preparation of each run (20
passes by default). If it does not reach a fixed point, the run reports
`incomplete_baseline`, with coverage `[0, 0)` and no interval readings or
peak. An optional nonnegative integer `event_budget` limits the number of
simulation events dispatched per run after preparation, which includes the time
before zero under BGP, Open/R or a tunnel controller. Timers, deliveries and
maintenance deadlines cancelled before their time do not count. If the next
timestamp cannot be completed within that budget, Sim reports
`budget_exceeded`. Coverage ends just before the unprocessed instant. An exhausted budget does not shorten a window if
there are no more events inside it. The requested horizon stays unchanged
and offsets outside actual coverage receive the stop reason. Check `TimeRunResult.covered`
before using a measurement that needs the full horizon.

### Numbers and forwarding captures

Sim uses the exact numbers supplied by NetLab-Model. A model float means
the shortest decimal spelling that reads back to the same binary value.
NetLab-Model supplies the exact offer after scaling. A drawn scale applies
to a whole run, including every outage, recovery and capture. The offer
rounds up once to whole quanta before NetLab-Model splits it among leaves.
A Python float passed separately, such as a capture offset, keeps its
exact binary value. Time table reductions use integers for whole quantities
and exact fractions for nonintegral values. NetLab-Model checks time rows at
attachment and when building the answers document.

`Outputs` checks `delivery` and `tables_at` when it is built. `delivery` is `True` or
`False`, and `tables_at` is a sequence of `int`, finite `float` or
`fractions.Fraction` offsets. Strings, byte strings and booleans are refused.
An invalid offset is reported with its field and position, such as
`outputs.tables_at[1]`. `run` requires distinct offsets in
`[0, horizon)`, in model time units. A capture sees the forwarding tables
installed after that instant's events. Without capture requests,
`TimeRunResult.tables_at` is `None`. When captures are requested, each entry
has an `instant` and either a `table` key into `TimeStudy.records` or a `reason`
for unavailability. Entries follow the order of the requested offsets. The record
includes forwarding-router identities, the routed case, next hops and
weights, and whole-unit offers. Soft drains in force are recorded in
`case.drain.soft`, including the sending end of a drained direction.

To replay a capture, give
`netlab_model.build_results` a mapping of the form
`{"results": {"snapshot": record}}` and refer to `snapshot` in a placement
question's `forwarding.table`. Pass the result to `netlab_model.ask` as
`results=` and run the placement with NetGraph. A transient loop, a
hard drain or a delivery-only drop can prevent a capture. The run keeps
its measurements. Insufficient link capacity does not make a table unavailable.
Replay applies the original model's link capacities to the recorded
offers. While a campaign has changed a nominal capacity, the table
format cannot reproduce the live state. Such offsets report
`unsupported_capture_action`. Delivery and load measurements continue.

An event's effective drain change names the hard and soft targets in force.
The model's drain policy determines their metric changes and last-resort
behavior, so the event does not repeat those actions. Releasing the last
drain records empty target sets.

### Direction load series

Set `Outputs(loads=True)` to collect both directions of every wire, or
pass a tuple such as `Outputs(loads=("A-C",))` to collect both directions
of each listed link. The default `False` leaves collection off.
`run` binds the selection through NetLab-Model before simulation. Use exact
link addresses, including the member index of a counted link. NetLab-Model
refuses empty tuples, duplicates and unresolved or ambiguous addresses.

After `netlab_model.attach`, `study.scopes` holds the roster, and
`run_result.loads` holds the corresponding series. For each scope,
`series.directions[i]` gives the intervals for `roster.directions[i]`.
An interval has `start`, `end`, `value` (traffic carried) and
`capacity` (available capacity). Load intervals use exact `int` or
`Fraction` values, including for whole quantities. Times are in the model's
time unit, and traffic and capacity are in its rate unit. Intervals include their
start and exclude their end. Equal neighbouring readings are merged.
Every direction has readings only within the run's actual coverage.
A side configured with zero capacity reads zero for both values.
A hard drain or a drop can leave capacity available while traffic is zero.
`series.loop_intervals` covers the times when any demand in the routing
scope lost traffic to a loop. These intervals are available with delivery
rows disabled and include loops outside the selected links.

`series.loss` records rates by cause and demand priority. A row's `out`
names the direction at its sender, `in_` names it at its receiver, and
`at` names the router for loss of traffic it originated. For example, if
A→B carries 100 Gb/s out of 130 over 10 seconds and all loss is from priority 1,
the row for direction 0 in the answers document is:

```json
{"out": 0, "cause": "capacity", "priority": 1, "intervals": [[0, 10, 30]]}
```

Multiplying rate by duration gives 300 Gbit, or 37.5 GB. The cause can be
`capacity`, `down`, `drop`, `hard_drain`, `loop` or `no_route`. A failed
direction still chosen by a route records `down` at its output. At a router
without a route, its own traffic is lost at `at` and arriving traffic on
the respective inputs. A loop is recorded on the input where traffic returned.

Loss rows come with any enabled `loads` selection, including with
`delivery=False`. `out` and `in_` cover the selected directions and
`at` covers all routers. Within coverage, an absent row or interval for one
of those places means zero. Unselected directions have unknown loss.

If the question's combined roster, load and loss series exceed the collection limit of
16 MiB in estimated compact JSON bytes, all its studies omit `scopes` and
`loads`. The live answer's
`load_size_limit` gives the limit and the context in which it was exceeded.
Loss, downtime, peak, requested delivery and captures remain available.

### Supported routing

Sim supports at most one routing domain. If present, it must include every
leaf router. Use shortest paths with equal shares or a weight table, [Open/R](#openr-in-a-model), or
[BGP](#bgp-in-a-model) with `admission: none` and `igp: shortest_paths` or
`igp: open_r` inside an AS. Demands can also use
[centralized meshes](#tunnels-and-their-controller). Sim installs all
eligible equal-cost next hops, including parallel links, with no fixed group
width. Under BGP, `multipath: false` limits a router to one BGP path. Each
resolved demand leaf needs one source and one destination.

A router without entries in the weight table splits equally. A router with
entries needs a weight for every installed next hop when a demand can reach
the router over positive-weight hops.
During convergence that can include a link back to the source in a transient
loop. The tables count as they stand after all events of an instant, time 0
included. A missing weight refuses the question with the router, link, time
and failed elements. A zero weight sends no traffic on that hop. When all
installed weights at a router are zero, traffic reaching it is lost there.

A link between two ASes needs capacity in both directions.

Sim refuses automatic quantum planning, multiple domains,
pinned routing, TE routing outside a mesh, multi-end `combine` demands, binding controlled admission,
active zero metrics, positive asymmetric wire capacities and directional
carrier-down faults. NetLab-Model refuses per-demand `exclude` when binding a
time question. A model configures no SRv6 locators, SIDs, policies or steering
of its own. Sim makes those that [tunnels](#tunnels-and-their-controller) need. A multi-domain refusal identifies the routing
domains, not overlapping failure groups. When whole-unit capacity sharing
does not settle, the refusal identifies the priority, demands and links
involved. A delivery-only drop can affect just one direction while the
carrier stays up.

### Limits

In the native simulator, dense cycles of recursive static routes can require
exponentially many searches as the depth limit grows because different paths
exclude different ancestors. The default depth limit is eight prefixes.
Dense cycles can still require many searches at that limit.

### Traffic accounting

Loads, capacity and utilization use the model's payload rates. A direction
with zero effective capacity carries nothing and is excluded from the peak.

Lower priority numbers are served first. At one priority, all sources send
their offers on the installed forwarding. A binding direction gives each next
unit to the claim with the greatest ratio of arrivals to one plus the amount
already passed. An exact tie goes to the claim whose name sorts first. For
example, offers of 4 and 12 on 12 pass 3 and 9 at resolution 1. Within a claim,
Sim divides the passing units among its sources, then among each source's
entries, by the same rule. Tunnels of one demand that share a link are entries
of their own, in the order of the routers ahead of them. If traffic crosses a
link again later on its way, the first crossing passes first. The same rule
splits units among a group's next hops using their weights. An exact next-hop
tie goes to the next router whose name sorts first. So does a tie between
tunnels: at the first router where their paths part, the name that sorts first
wins. Names of links matter only between parallel links. Controlled admission
is supported only when no direction binds. Sim refuses binding controlled
admission, naming the direction and claims.

A failed source or destination excuses its own traffic immediately, including
traffic in a mesh. Interface addresses and static host routes with only
`receive` next hops both identify local destinations. A shared address stays
available while any owner is enabled. Excused traffic contributes neither
loss nor downtime. An outage at a transit
router or link does not excuse the demand.

A route to a directly connected subnet forwards only to an address that the
peer owns on that link. Otherwise the traffic is dropped locally. IPv4
network and broadcast addresses on prefixes shorter than /31 are not
forwarded.

An arriving share that revisits a router is lost after charging the closing
direction once. Other shares keep going. A router knows a packet by what it
looks up there. Traffic that reached it in a tunnel ending there and comes back
outside one is lost, and so is traffic that comes back to the head of its
tunnel. A router that only carried the tunnel has not looked up the packet
inside. If the assignment of histories at a
merge can change where shares loop, the run is refused and names the router
and demand.

### Demand over time

For a time question, Sim reads the run's initial offers and schedules one
demand boundary at a time. It rounds each changed offer to whole units
before splitting it among endpoints. A `demand_change` event names the
demand record at every scheduled step, including steps that round to the
same units. These events leave the quiet interval intact. A simultaneous
routing change still restarts it. Control runs follow the means. Sampled
runs follow their own draws, including any `redraw` clock.

Within a run, Sim can reuse a placement when every source offers the
same units again on an unchanged network. For example, a daily profile
with 48 half-hour steps can reuse the first day's placements on later
days. Sim keeps at most 64 reports and reduces that number on large
networks. Eviction only causes a fresh calculation. An outage, repair
or forwarding update invalidates the stored placements.

### Maintenance and gates

A `health` policy observes the state of each selected group. Its
`require` accepts two bounds. `min_up` counts members outside the
`down` state. `min_passing` also excludes members in the `drop` state.
A drain leaves both counts unchanged. Neither bound needs traffic.

The following monitor drains a router after five continuous seconds
in `down`, `drop` or a succession of the two. It keeps the drain until
the router has been healthy for two seconds.

```yaml
health:
  silent:
    nodes: '**'
    require: {min_passing: 100%}
    for: 5
    hold: 2
    phases: [{drain: hard}]
```

With a fault on [1, 10), the group is unhealthy on [1, 10) and drained
on [6, 12). Repair at 6 prevents the drain if the group stays healthy
after starts at 6. A task taking another member down at the same instant
continues the original violation and its clock. A policy without phases only
observes. Each row of `TimeRunResult.health` identifies the group, its
`broken` intervals and its `drained` intervals with zero-based phase numbers.
The end of coverage closes any open intervals.

List-form maintenance runs the bound plans together. Each task must fit
in one window. A `period` repeats the window. Each phase replaces the
previous one at its `after` offset from the start. Map-form maintenance
runs one task per study from zero, bypassing admission and windows.
Group monitors remain active.

The plan's `max_parallel` counts running jobs. A live update with
`phases: []` takes one place and leaves the target in service. The
plan's `require` checks the current group bounds before admission.

Pending tasks and automatic withdrawals share a queue. Work becomes ready
at its first fitting window and a withdrawal when its timer expires.
Earlier readiness wins, then `order` breaks ties. Tasks respect domain
`max_unavailable` limits throughout the work. A monitor respects the
limits it names in `respect_limits`. A start can leave an existing excess
unchanged. If simultaneous eligible actions compete and their ranks
cannot settle the order, `disputed` ends coverage before that instant.
Sim tries a denied action before all tied winners together. This covers
a task that needs two places taken by different winners.
The run reason gives `instant` and the competing `members`. A dispute
seen only in a forecast makes the candidate wait. A later repair may
prevent the projected conflict altogether.

If a later action starts after an earlier refusal, Sim retries the waiting
actions in the same order at that instant. For example, another shutdown
can move traffic onto a spare path and clear a loss check. With `for: 0`,
that shutdown can also withdraw a whole group. Another member of the
group can then start work without using another place under the limit.
A final health check can also restore a group or end its withdrawal.
Sim retries waiting actions after each such change, keeping the original
ticket order and wait reason. If a new shutdown breaks the group again,
its observation clock starts afresh at that instant.

The event log gives phase changes and wait reasons. A wait separates
independent batches of starts. A task may return to the queue before
its first down phase. If it stays in the queue until coverage ends,
it counts as `not_started`. Once down, it finishes its remaining phases.
A shutdown that breaks an installed tunnel records `tunnel_down` with
the first failed link on the tunnel.
Each plan in `TimeRunResult.tasks` has counts of `done`, `not_started`
and `not_finished` tasks, and an `end` when all have finished. Completion
at the end of coverage counts even though its event is outside. Every task
not done there has a report, `task_still_running` or `task_never_started`,
also in a run that stopped early.

A plan's `gate` can name health policies and static questions. For a
policy, every group where the task takes a previously available member
must satisfy its bounds throughout the projection. The task also answers
for a member that it takes only with other work that is down at the same
time, such as a link whose two cables are under repair together. The policy's `counts`
selects whether failures, work or both affect its reading. Sim checks
the bounds immediately, without waiting for the withdrawal timer.

For static questions pass a callable as `run(request, gate=gate)`.
Its `GateRequest` gives the question names, exact `time`, current `case`,
work already `admitted` at this instant, and the `candidate`. The latter
is `None` when checking running work after a change. The projection
includes the proposed start, all known phases, reactions and returns.
From receipt of a notice it also includes the announced cut and repair
within that interval. An active fault without a notice persists to the
horizon unless a projected installation removes a matching fault. Sampled
repair times stay hidden. A notice during preparation leaves the task
running until its check before shutdown. A task that cannot finish or leaves a new
reaction deadline beyond the horizon waits.

Sim compares the network with and without the proposed task at each
projected instant. A gate checks the states where the work makes a
difference. A second identical soft drain only starts to matter when
the first one ends. A peak starting at 6 cannot block work from 4 to 6
if the network would be the same at 6 without that work. For a live
installation (`phases: []`), the gate normally applies throughout
the task, including its start and excluding its end.

Both forecasts follow health timers and announced outages. Different
timers alone do not trigger questions. They can still lead to different
withdrawals after the task ends.

Suppose a group withdraws after four seconds down and stays out for
three seconds after recovery. An announced cut from 17 to 21 ends just
in time to avoid withdrawal. Work from 15 to 17 on the same target
makes the group withdraw at 19. Even with no timer running at 19,
the gate checks the repair at 21 and the hold up to, but excluding, 24.

If failures or other shutdowns already take the entire target down,
even a live installation contributes no questions there. An earlier
automatic withdrawal of a down link only matters if it affects other
working elements or still differs after the link returns. A known
repair can bring the task's questions back into scope. If only the
installation clears a matching `down` failure, the target would stay
down without that installation. Other tasks see the repair.

A target with `effect: drop` still attracts traffic. A gate checks a
drain that can overload a neighbor. A live repair that clears a drop
tied to the installed value can start while the fault persists.
Both forecasts include that repair and any resulting release of a
group withdrawal. The gate still checks additional effects of the
work, such as a temporary drain or a change in link capacity. A
timed fault that survives the installation gives no such exemption.

While the candidate affects the network, Sim also asks the questions
of running tasks that still affect it. When checking running work
together, Sim compares against a forecast without those tasks.
Changes in the applicable questions produce separate calls.

For each `(at, case)` in `call.states`, ask each question using
`netlab_model.ask(model, name, base=case, at=at)` on the producing model.
For a final check exactly at the horizon, add `before=True` to read the
last value within the run. With constant offers and no notices each distinct projected
case appears with its first instant. It includes
active faults and the tasks that are down. For example, on a three-rail
route, a second rail taken down by work can leave forwarding unchanged
while making one more cut fatal. The gate sees both states.
Return a `GateResult` tuple with the blocking entries, each marked with
its projected `at`. Return `()` if every check holds. Violations make work
wait. Sim reuses a denial while the network and relative projection stay
the same. It checks again before shutdown and revisits a block on running
work when a phase changes or a group returns.
A refusal sets `gate_refused` and ends coverage before that instant.
The result keeps the diagnostics and covered measurements. An exception
from the callback propagates unchanged. The standalone command refuses
a plan requiring an external callback.

When a gate question has known changes in demand, Sim tests projected
states at those changes too. If a phase would start Δ seconds after
admission and demand changes at B, the next opportunity can be B − Δ.
This includes later phases of a health reaction caused by the task.
For example, a drain that softens after 10 seconds can let work start
at 2 when peak demand ends at 12. The same rule applies to announced
outage boundaries. If shutdown follows two seconds of preparation,
a known repair at 9 can allow a start at 7. This also applies after a
task returns to the queue at shutdown. Its next attempt includes the
full preparation again. A new forecast time alone does not repeat a
wait for the same violation.
For another job's completion, Sim waits for the actual event. An interruption can change that deadline.

### Campaigns

A campaign sets desired attribute values or link capacities on
successive groups of targets.
The plan selected through `via` supplies the windows, duration, phases
and admission rules. A target can run one installation at a time.
The job takes all eligible changes for that target and plan at its
start. Only completion changes the installed values. A later campaign
can take over a field while the job runs. Sim checks what still needs
installing after completion. A new failure of the target interrupts
the job and leaves the old values in place.

For a link, `set: {capacity: 20}` installs the same positive nominal
rate in both directions. Use the model's rate units. Sim checks each
proposed rate against the resolution and its whole-unit limit before
the run. An equal rate needs no installation. A link with half its
circuits working carries 10 of the new 20. Repair restores the full
20. The controller reads the effective rate on its next cycle.

A gate sees the new rate at completion, including an installation
with `phases: []`. A reduction extends the forecast through the
horizon. For example, a reduction from 20 to 10 takes four seconds.
Demand rises from 8 to 12 at 6 and returns to 8 at 12. A zero-loss
gate can allow work to start at 8 and complete at 12. An increase
does not extend the forecast beyond the task and its reactions.

At equal readiness and plan rank, the earlier campaign goes first.
Within one campaign, `first` and `any` give the selection order.
Unordered targets or campaigns with the same start can cause a
`disputed` result if they compete for the last place.

Each stage must meet its `done` threshold for the full `hold`.
A sick campaign pauses new installations. If it stays sick for the
stage's `rollback.after`, it closes. A later campaign that owns the
field and can install takes precedence, even while waiting for a window.
Otherwise the closing campaign's rollback plan restores the last value
actually installed here by a campaign that remains open, or the initial
value. This can restore a version that previously failed on this target.
An earlier campaign that never installed its version here must still
schedule its own installation. A recovery can cancel a waiting rollback
with `task_withdrawn`. A rollback already running keeps its assignment.
If rollback would leave the value unchanged, the owner can request its
installation immediately. A sick successor stays in the queue while the
previous version rolls back. Each running task keeps the selection order
it had at admission, even if its campaign pauses before shutdown.

Failures tied to values see all installations completed at that instant.
A `while: matches` failure clears when the target stops matching.
A timed repair continues across replacement. The same uninterrupted
exposure cannot trigger another failure after repair. Reinstallation
starts a new exposure even during repair. Sim checks campaign health
after applying simultaneous repairs and failures. Campaign work on a
failed target still obeys the other admission rules. Without a notice
the operator cannot foresee the repair. For example, two parallel paths
can each carry the full 12 Gb/s. R1 fails from 0 to 2 s and R2 from 1 to
30 s. Normally the one second of overlap costs 12 Gb. Work starting with
R1 down at 0 s and holding it down until 10 s costs 108 Gb, even with
`max_loss: 0`. Repair does not reopen a committed shutdown.

A queued replacement
that clears a matching failure can satisfy `min_up` for the group.
Gate projections freeze campaign decisions and introduce only announced outages.

The event log records values in `task_start` and `task_end`, interruptions,
withdrawn waits and changes in campaign health. The `targets` of
`campaign_affected` name only targets affected for the first time.
In `campaign_sick` they name every target currently counted as sick.
A change of targets at the same count produces another event and keeps
the original rollback deadline. The same target may finish
several jobs. After `netlab_model.attach`, the run's `campaigns` give stage
and health histories. Its `values` give counts by field over time, the
peak number of distinct values (`most`) and its total duration (`most_time`).

### Standalone command

Use `netlab-sim run MODEL` with a NetLab-Model file. Repeat `--library FILE`
to load model libraries. Repeat `--question NAME` to select questions. With
no selection the command runs all questions. NetLab-Model orders the
questions and builds the shared
answers document, including the NetLab-Model and NetLab-Sim versions
for an answer from Sim. Read the document with
`netlab_model.read_answers` without loading the input model.

The default path is `<model_stem>.answers.json` in the current directory.
Use `-r FILE` or `--results FILE` to choose another path, and `-r -` to
write only to stdout. `--no-results` runs and checks the selection without
building a document and cannot be combined with `-r`.

All selected questions must answer and the document must pass validation
and UTF-8 encoding before publication. The command replaces a destination
file atomically and preserves an existing regular file's permission bits.
A new file gets the process's default permissions. The staged data is
private to the owner until the final mode is set just before replacement.
An interruption during writing removes the temporary file. An interrupt
immediately after its creation, before cleanup is registered, may leave
a temporary file. A refusal leaves an existing destination unchanged and
prints no answer document on stdout.
A stdout write error exits with status 1. Bytes already accepted by the
reader cannot be taken back. An `incomplete_baseline` run fails the whole
selection and names its question and status on stderr. It also fails with
`--no-results`. A `deadline_exceeded` run still reports its measured
window. The command exits with 0 for success, 1 for a refused or failed run,
2 for invalid arguments and 130 on interruption.

### Installed wheel checks

From the repository root, after [development setup](../README.md#development),
install the wheel build tools and NetGraph in the same environment.

```bash
venv/bin/python -m pip install 'setuptools>=77' wheel 'ngraph>=0.30.0,<0.31'
bash .superset/check-model-adapter.sh
```

The script builds a local Sim wheel without fetching dependencies and checks
attachment, answers publication and recorded-table replay. It requires the
same tests to be collected in the checkout and with the wheel installed.
A skipped adapter test fails the check.
Only the replay checks need NetGraph. Sim itself answers time questions
without it.
