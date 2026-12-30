# Changelog

## 0.4.0 - YYYY-MM-DD

Loss of tunnel traffic in a temporary loop could be wrong in 0.3.0, and a run
with meshes now settles at the rates of a placement question: ask questions with
meshes again. Time questions can now follow changing demand, maintenance in
phases, health policies, announced outages and staged campaigns. Model runs use
NetLab-Model 0.5.x, which changed the form of maintenance plans and can draw
other random failures for the same `seed`. A `gate` or `controller` callback
written for 0.3.0 needs the changes below.

### Changed

- **One-way links under BGP**: **BREAKING** Model time questions now refuse a
  link with capacity in only one direction under either BGP IGP. Give the link
  capacity in both directions or remove it. Select the whole link for a carrier
  outage, or use directional `drop` if routing messages should still pass.

- **Loss on a full link**: each pair of a `pairwise` demand now competes for
  capacity as a demand of its own, as in a placement. Sim 0.3.0 made the pairs
  compete together, so delivery by pair and total loss can change. Run time
  questions with `pairwise` demands again. Exact ties at the same priority go
  by demand address, then by pair order.

- **Installation**: **BREAKING** NetLab and NetGraph install Sim and Model
  together. To run model files with NetLab-Sim on its own, use the
  [`model` extra](docs/reference.md#model-time-questions) to select
  NetLab-Model 0.5.x. The model runner refuses 0.4.1.
- **Maintenance**: **BREAKING** Plans are written with `phases`, shared limits
  are `max_unavailable` of a domain, and `health` policies replace
  `mitigation_time`. See the
  [changes of NetLab-Model](https://github.com/networmix/NetLab-Model/blob/v0.5.0/CHANGELOG.md).
  If the `order` of competing work does not settle which goes first, the run
  ends as `disputed` and names the work.
- **Answers files**: **BREAKING** `netlab-sim run` writes `netlab-answers/10`, and
  NetLab-Model 0.5.0 opens no other version. Run the questions of older files
  again. In a run’s `convergence` record, `stable_from` replaces `start`. Read it
  in Python with `TimeStudy.value("stable_from", case)`, which replaces
  `TimeStudy.value("convergence", case)` and gives the start of the final stable
  interval measured from time zero. The `cause` of `failed` and `repaired`
  events is now a record with `kind: case`, `process` or `value`.
- **Meshes settle at the rates of a placement**: the demands of a mesh with the
  same head and tail now take its LSPs in one sequence of units, and on a full
  link the LSP with the lower number goes first on a tie. Before, each demand
  gave its first unit to the first tunnel, and LSPs on one path were merged into
  a weight, so losses could differ from those of a placement question. Under BGP,
  LSPs of two heads that meet on a full link now share it as two and not as one.
  Run questions with meshes again. See
  [how traffic is divided](docs/reference.md#tunnels-and-their-controller).
- **`switchover` at the head of a tunnel**: NetGraph 0.30 lays the LSPs of a
  mesh over paths that it left unused before. A failure on such a path can make
  a time question need `switchover` on the node where the tunnel begins, and the
  question is refused with `write switchover for this tunnel head` where 0.3.0
  answered. Write `switchover: false` if the head does not move the traffic by
  itself.
- **Links that lose traffic for each other**: if demands cross full links in
  opposite orders, a run now goes through the same rounds as a placement question
  and comes to the same rates, also while other traffic is in a loop. Before, it
  could settle at other rates or refuse where the placement answered. The refusal now names the moment. See
  [traffic accounting](docs/reference.md#traffic-accounting).
- **Tunnel controllers**: **BREAKING** a `controller` callback returns each
  tunnel with the numbers of its LSPs in `lsps`, not with a `weight`, and the
  events of a run have them too. A number that the mesh does not have is an
  error. `links` and `lsps` are tuples, and the numbers in them, `head` and
  `tail` are of the built-in type `int`. Convert the integers of NumPy, which
  0.3.0 accepted. The `loads` of the topology say what older traffic beside the
  meshes takes on each link. Pass them on: a controller that ignores them places
  LSPs on links that this traffic already fills.
- **Reuse between runs**: consecutive runs with the same offers at the start can
  begin from one settled network, with its timers and sessions, and so take less
  time. Sim also reuses the answers of the controller if you pass
  `repeatable_controller=True`, which says that they depend only on the topology
  and the offers. See [Tunnels and their
  controller](docs/reference.md#tunnels-and-their-controller).
- **Refusals**: **BREAKING** a question that Sim does not answer is refused
  under the rule `not-implemented`, not `release-1`. A refusal after the failure
  at time zero names the elements that failed. It is a
  `netlab_sim.frontend.RunRefused`, a subclass of `netlab_model.Refused` with
  the causes of that failure in `causes`. A refusal that only reports missing
  facts stays a plain `Refused` with their places in the model.
- **Rows of delivery** cover consecutive intervals with the same rates and the
  same losses by cause, so an answer can have fewer of them.
- **Random failures**: **BREAKING** A question with `random_failures` can give
  other numbers for the same `seed`, so run both sides of a comparison again.
  Random failures that only a rule states had no effect if no question stated
  `random_failures` itself, and now run. A gate question with `iterations` has
  draws of its own.
- **Gates look ahead**: before work starts, a gate checks the whole time that it
  will affect the network, with the outages, repairs, demand changes and drains
  known by then. Before, it checked only the moment of the start. Work that would
  do harm later now waits. See
  [maintenance and gates](docs/reference.md#maintenance-and-gates).
- **Gate callbacks**: **BREAKING** `GateRequest` has no `candidate_case` and
  `candidate_effect`. For each `(at, case)` in `states`, call
  `ask(model, name, base=case, at=at)`, with `before=True` if `at` is the horizon,
  and put `at` in each check that you return. See the
  [reference](docs/reference.md#maintenance-and-gates).
- **`event_budget`** no longer counts timers, deliveries and deadlines that were
  cancelled before their time, so a run can cover more of its horizon.

### Added

- **Steps of the recovery**: `Outputs(recovery=True)` records the changes of
  forwarding and the steps of detection, messages, routing and FIB that led to
  them, with the event of a step if Sim can identify it. The tables include
  routes for local delivery and the ability to end a tunnel. The trace checks
  transitions on each physical carrier before attributing a link change.
  Tunnel paths follow the installed policies, including while a head is
  disabled. Binding SIDs stay in place until the heads withdraw the lists
  that use them. The record includes the installed binding continuations of
  long paths. A controller installation records its time, the cycle, when that
  cycle read the network and had its answer, and when the first and the last
  event that was new to it occurred.
- **Fullest direction**: `Outputs(fullest=True)` records the link direction with
  the greatest share of its capacity in use in each interval of a run, without
  the loads of all links.
- **Runs in parts**: `netlab_sim.frontend.TimeRuns` computes ranges of the runs
  of a question, for example in several processes, and assembles one result in
  the order of the runs and with one limit on loads for the whole question.
- **Check before a run**: `netlab_sim.frontend.check_request` finds what Sim
  would refuse in a question, also while forwarding is changing, and
  `netlab_sim.frontend.open_r_timers` reads the Open/R timers of a domain, with
  defaults, in the time unit of the question.
- **What an AS announces**: a router with `ebgp_export: own` in the model, or
  `BgpConfig(own_only=True)`, announces to external peers only paths that are
  empty before it adds its number, so the AS carries no traffic between its
  neighbours. See [BGP in a model](docs/reference.md#bgp-in-a-model).
- **One AS number in several places**: a router accepts paths that contain its
  own AS number up to `allowas_in` times, from the model or
  `BgpConfig(allowas_in=1)`. The default 0 ignores them, as before. Parts of an
  AS that only other ASes join have LSPs and tunnel ends of their own.
- **`netlab_sim.bgp`**: the rules for choosing and advertising BGP paths and for
  dividing whole units, without a clock. NetGraph 0.30 uses them to answer
  placement and scale questions about BGP domains with the state in which a run
  settles, so NetGraph now requires NetLab-Sim. See the [shared
  rules](docs/reference.md#shared-bgp-rules).
- **Drains below a mesh**: under BGP a soft drain with `as_path_prepend` can take
  the traffic of a `centralized_te` mesh off a router or a link.

- **Demand that changes with time**: a run follows the demand profiles and
  redraws of the model. With uncertain demand, each run has a draw of its own.
  See [demand over time](docs/reference.md#demand-over-time).
- **Health policies**: a run drains groups that break their policy and reports
  when each group was unhealthy and drained, and the first bound it broke.
- **Maintenance in phases**, with repeated windows, `max_parallel`, `require` and
  work that leaves traffic up. The result counts the tasks done, not started and
  not finished.
- **Campaigns**: a run rolls out attribute values or link `capacity` in stages,
  pauses on unhealthy targets and rolls back. While a link has another capacity
  than the model gives it, a table capture reports `unsupported_capture_action`.
  See [campaigns](docs/reference.md#campaigns).
- **Announced outages**: gates know an outage with `notice` and its repair in
  advance, and each element gets an `outage_notice` event.

### Fixed

- **Loops of tunnel traffic**: traffic that left a tunnel and came back to the
  router where the tunnel ends or starts went on, and is now lost there like other
  traffic in a loop. Loss and downtime of `loss_over_time` with a mesh could be
  too low, down to zero, or too high. `loop_intervals` could be missing.
  Ask again every question with a mesh whose traffic can turn back while routers
  install new tables.
- **Splits of tunnel traffic**: outside a temporary forwarding loop, a router
  now splits the traffic of each pair together, whether it came in a tunnel or
  beside one, and gives an odd unit to the next router whose name sorts first.
  Before, it split each part alone, and behind a tunnel the name of the link
  decided the tie. Loss could be too high or too low, and renaming a link could
  change it. Inside a loop, the router applies the forwarding weights to each
  arriving path separately. If a full link leaves that division ambiguous, Sim
  refuses the question and names the router and the demand.
- **`tie_break: fewer_hops`**, the default of a forwarding, was refused if written.
- **A missing `fib_update_time`** ended the run with an `ExceptionGroup` that did
  not name it if `spf_delay` was above zero. It is now refused like any other
  missing value, once and with its place in the model.
- **Work that another start makes safe**: a task whose gate refused it was not
  checked again when other work started at the same instant, and could miss its
  window. The gate is now asked again at that instant. Other limits can
  still delay the start.
- **Work on an element that is already down** waited if its gate found a loss that
  the work did not cause. The gate now allows it if it changes nothing in the
  network. Other limits can still delay the start.

## 0.3.0 - 2026-12-23

### Added

- A single-area Open/R agent and model time questions with `routing: open_r`
  or `igp: open_r` under BGP. Restarting with a port down preserves the
  original recovery deadline at the peer. Reverting a metric keeps the
  scheduled publication. See [settings](docs/reference.md#openr-in-a-model).
- With centralized meshes, Open/R advertises both loopbacks and delays
  removing both routes. The controller reads the newest publications across
  all enabled routers, including soft metric increments. Each peer chooses
  its own parallel link. Internal BGP sessions wait for both paths to open.
  Both BGP peers initiate. The first handshake establishes one session
  regardless of which peer has the lower AS number or address.
  Model checks selected routing modes before asking for timers.
- `AgentOutput.table_pending` keeps a port change waiting for a calculation
  that spans several agent runs.
- **Tunnels and their controller in time questions**. The demands of a
  `centralized_te` mesh take strict SR tunnels, between second loopbacks that
  BGP gives as next hops for their prefixes. `run(request, controller=...)`
  calls a controller at every read of its cycle and installs the paths it
  returns. The run records the period, the delay and the phase, and events name
  the tunnels that fail and those that each cycle replaces. See
  [Tunnels and their controller](docs/reference.md#tunnels-and-their-controller).
- **SR policies that a controller owns**. A policy with `validate=False` keeps
  its segment lists until the owner replaces them. `PolicyClient.sync` replaces
  all of a client's policies on a device in one change. `PolicyByClass` picks a
  policy by DSCP after the route is found. `End.B6.Encaps.Red` continues a path
  with another policy, and a `persistent` End.X stays installed while its port
  is down. See [SR policy groups](docs/reference.md#sr-policy-groups).

### Changed

- The `model` extra requires `netlab-model>=0.4.0,<0.5`.
- A model question with a weight table no longer needs a weight for every
  sending direction. A router without entries splits equally. A router with
  entries needs one for every next hop that carries a demand, also while
  routing converges, and the refusal names the router, the link and the time.
  A next hop replaced in the same instant, such as by a drain at time 0
  without delays, needs none.
  A weight of 0 gives the next hop no traffic. If all installed next hops
  have zero weight, traffic arriving at that router is lost there.
- Under BGP, remote next hops follow IGP reachability and cost. A failed
  port affects local forwarding until the IGP changes its route. A port
  that returns can carry traffic over the retained route. In a two-exit
  backbone carrying 40 Gb/s through the failed exit with Open/R, loss
  rises from 3200 to 43800 Gb/s·ms at a BGP decision delay of 10 ms and
  from 18800 to 52000 Gb/s·ms at 200 ms. Both IGPs update recursive
  forwarding on route replacement without waiting for BGP.
- With `local_repair`, a head also skips a segment list whose first port it
  sees down, as it already did for the next hops of a route. Before, the
  traffic of that list was lost until the next table.

### Fixed

- A failed mesh destination excuses its demands just like a failed IP
  destination. An outage at a transit router still counts toward loss.
- An open FIB window now sees a detected loss of a direct eBGP peer
  during a pending `shortest_paths` calculation, including one triggered
  in another AS. Internal ports still wait for their own IGP table.
- When a router stops, each neighbour detects the failure independently.
  An earlier report on another link could hide the failure from the IGP.
- A port going down or coming back could start the installation timer
  before Open/R supplied a new table or withdrew a retained route.
- A router restarting after a reported outage sees a port that failed
  during the outage as down from the start. Open/R adds no flap penalty.
  Losing an established neighbour flushes pending metric and adjacency
  changes even before that neighbour's first publication.
- Tunnels of one demand that share an overloaded link now divide its capacity
  by highest averages, as different demands do. Before, the first tunnel took
  all it asked for and the others the rest: 16 and 8 of 24 instead of 12 and 12.
- Traffic that leaves an SRv6 tunnel for a port that is down is now lost on
  that link, as other traffic is. Before, traffic reports placed the loss on
  the router.
- Replacing an SR policy with one that has fewer segment lists raised
  `IndexError`.

## 0.2.6 - 2026-12-23

### Changed

- Time questions over BGP run faster on larger networks. A new forwarding
  table reopens only the sessions whose own routes it changes, and a session's
  path is traced again only after something on it has changed. Results are the
  same.

### Fixed

- A time question can take down a link record that holds other links. The
  answer now names the wires that went down; before, NetLab-Model refused it.

## 0.2.5 - 2026-12-22

### Added

- **BGP in model time questions**. `routing: bgp` in a NetLab-Model domain runs
  BGP between ASes and over a full iBGP mesh, with `decision_delay`, link
  `delay` and drains by `as_path_prepend`. It needs NetLab-Model 0.3.3. See
  [BGP in a model](docs/reference.md#bgp-in-a-model).
- **BGP agent**. `BgpAgent` runs eBGP over links and a full iBGP mesh between
  loopbacks on native networks. See [BGP](docs/reference.md#bgp).
- `as_path_prepend` in the device and Ethernet port configuration lengthens
  the paths that a drained router or link advertises.
- `AgentConfig.route_results`. Set it to `False` for an agent that should not
  run again when its own routes are installed.
- Agents can leave a session with `SessionOp('leave')` and hear nothing more of
  it, open one that waits for its peer without a time limit (`timeout=None`),
  and read when a port last went down in `InterfaceView.lost_since`.
- `add_link(delay_back=...)` gives the reverse direction its own delay, and
  `EthernetConfig(igp=False)` keeps a port out of the IGP.

### Changed

- Agents run on [exact clocks](docs/reference.md): integer and `Fraction`
  times stay exact through timers, messages and sessions.
- When a port change affects only routes from agents, the FIB installation
  window opens with the new table, not with the port change. The router waits
  once for each agent run that was due.
- `Link.configure` refuses a negative or NaN `delay`.

### Fixed

- A router that was off for a moment lost its forwarding table if a neighbour
  meanwhile noticed an older cut of their link. Answers for such
  double failures could be wrong. In a check of 900 random time questions without BGP, one
  gave a different answer.

## 0.2.4 - 2026-12-22

### Added

- **Time loss series**. `Outputs(loads=...)` records where traffic was lost
  and why, by demand priority, alongside carried traffic and capacity. These
  series use `netlab-answers/4` and share the 16 MiB limit.

### Changed

- Plain-IP `FLUID` placement reports `EGRESS_DOWN` at the selected directed link
  (`edge:<id>`) when there is a physical link for the unusable egress.
  The corresponding attempts count toward that direction's offered traffic.
  A loss without a selected physical link keeps its device location, as does
  `EGRESS_DOWN` on the `HASH` path when the selected egress is unusable.

- `Network.register_client` takes the device first: `register_client(device, profile)`.
  Code that calls it with only a profile must register the client on each device
  where it submits routes directly. Devices can now use different profiles for
  the same routing client.

### Fixed

- Keep failed legs distinct when allocating whole traffic quanta in a weighted
  group with multiple failed links before the forwarding table is replaced.
  Delivery, loss and downtime may change even without `loads`. The corrected
  allocation can also change whether a time question requires `local_repair`.
  Direction loads and peak utilization can also change. A question with
  controlled admission can now be refused if the corrected allocation exceeds
  capacity.
- In equal-ranked groups with a discard, receive or local SID action, rows
  without a usable next hop report `UNRESOLVED` and are excluded from the
  installed entry's contributing rows.

## 0.2.3 - 2026-12-22

### Fixed

- Recursive IPv4 and IPv6 routes and next-hop tracking retain the explicit
  egress and peer MAC on unnumbered links.
- In a partly resolved forwarding group, rows with no resolved next hop
  report `UNRESOLVED` and are excluded from the installed entry's
  contributing rows.
- SRv6 steering rules with a source port require a transport header.
- Agent datagrams on aggregates require a usable outgoing address family
  at send and delivery.
- `settle` and `run_derivations` return successfully when the last eligible
  event fits exactly within the step limit.

## 0.2.2 - 2026-12-22

### Added

- **Direction load series**. Use `Outputs(loads=True)` or list exact link
  addresses to collect carried traffic and available capacity for both
  directions, plus forwarding loop intervals. If the series exceed the
  16 MiB collection limit for a question, its answer reports
  `load_size_limit` and retains its other results.

### Changed

- The `model` extra requires NetLab-Model 0.3.1 or later within 0.3.

### Fixed

- Time questions report current link capacity and peak utilization when
  NetLab-Model discards every demand.

## 0.2.1 - 2026-12-21

### Fixed

- Time questions install all eligible equal-cost next hops, including
  parallel links. The native resolution policy can set an explicit group
  width.
- Demands discarded by NetLab-Model, including self-pairs, no longer abort
  a time question. They contribute no delivery or loss.

## 0.2.0 - 2026-12-13

**BREAKING** NetLab-Sim answers NetLab-Model `loss_over_time` questions.
Install `netlab-sim[model]` and use the [worked example](README.md#answer-a-time-question)
to run a model from Python or the command line.

### Changed

- **BREAKING — Python API**. The public interface is `netlab_sim.frontend`
  with `run`, `Outputs` and `GateRequest`. The top-level package no longer
  exports the event engine or resources. The engine, native network,
  runtime, protocol agents and native studies are internal. Imports from
  `netlab_sim.core`, `.resources`, `.exceptions`, `.model`, `.runtime`,
  `.agents`, `.study` and `.cli` no longer work.
- **BREAKING — Command**. `netlab-sim run MODEL` reads a NetLab-Model file
  and writes one checked `netlab-answers/2` document to
  `<model_stem>.answers.json` in the current directory. Repeat `--library`
  to add model libraries and `--question` to select questions. Use
  `-r FILE` or `--results FILE` for another destination, `-r -` for stdout
  or `--no-results` to check the answers without writing a document.
- **BREAKING — Capacity**. Directed loads, utilization and capacity limits
  use payload rates. At a fixed `units.resolution`, capacity rounds down
  and offers round up to whole units. At resolution 1, a capacity of 2.5
  carries 2. A positive capacity below one unit is refused, including
  after a partial circuit cut. A direction with zero capacity carries
  nothing and cannot set the peak.
- **BREAKING — Delivery**. Lower priority numbers go first. With
  `admission: none`, competing demands share whole units on congested
  directions. With `admission: controlled`, binding capacity causes a
  refusal. Failed demand endpoints excuse their traffic. A forwarding loop
  loses only the traffic that revisits a router.
- **BREAKING — Timing**. Set `detection_time`, `spf_delay` and
  `fib_update_time` in the model. A new routing table can replace a pending
  one without moving its installation deadline. Events at the horizon are
  outside the measurement window.
- **Local repair**. With `local_repair` enabled, the sender skips failed
  next hops at local detection only if at least one usable member remains
  after hard drains. If it detects the loss of the last usable member or
  of all members at once, it selects from all installed members except
  those excluded by hard drains. Traffic sent to down interfaces is dropped.

### Added

- **Model questions**. The `model` extra requires `netlab-model>=0.3.0,<0.4`.
  Pass a bound request from `netlab_model.ask` to `run`, then attach the
  returned `Result` with `netlab_model.attach`. Ungated time questions
  run without NetGraph. Sim supports one routing domain with equal or
  explicitly weighted shortest paths.
- **Results**. Each `TimeStudy` holds a `TimeRunResult` per run. Check
  coverage and status before using loss, downtime, peak utilization or
  convergence. `Outputs` selects per-leaf delivery rates and forwarding
  captures for replay. `Result.native` gives each run's final covered
  loads as `((link, from, to), load)` pairs in study and run order.
- **Coverage**. `baseline_iterations` limits preparation. `event_budget`
  limits simulation events. The result distinguishes `incomplete_baseline`,
  `budget_exceeded`, `gate_refused`, `deadline_exceeded` and `converged`.
  A run must settle for the question's `quiet_time` after the last model
  event or forwarding change. The command refuses the whole selection
  on an incomplete baseline.
- **Failures**. Starting cases, scheduled outages, process faults and
  maintenance share one clock. Process faults use the question's seed.
  Contiguous or overlapping drops on a target share a mitigation timer.
  An outage active at zero appears in every published source case,
  including the control.
- **Maintenance**. Run plans with windows, limits and ordering, or study
  each task alone. For gated plans, pass a callback to `run`. It receives
  the current and proposed cases and returns NetLab-Model's `GateResult`.
  Waits and refusals preserve the blocking questions and their evidence.
  To run gated and static questions together, use `netlab run` with
  `netlab[sim]`.

### Fixed

- **Recursive static routes**. The native simulator resolves each prefix
  with its own depth limit. A cycle with a direct exit can install both
  routes. Adding routes at the start of a chain leaves the shorter paths
  installed regardless of prefix order.

### Removed

- **BREAKING — Integrations**. Removed the NetGraph scenario reader,
  `SimStudy` workflow step, scenario replay helpers, SONiC CONFIG_DB
  adapter and NetGraph-Core graph adapter. The command no longer accepts
  scenario files or produces workflow results.
