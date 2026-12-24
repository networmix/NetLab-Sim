# Changelog

## Unreleased

### Added

- A campaign can change link `capacity` at completion. Lost circuits
  reduce the installed rate. Gates check a reduction through the
  horizon. A table capture reports `unsupported_capture_action` while
  the installed rate differs from the original model.

- Scheduled outages can give advance `notice`. Gates see announced cuts
  and repairs, and can admit preparation in time for a known repair.
  Each element gets an `outage_notice` event without resetting quiet time.

- Time questions apply demand profiles and redraws throughout the run.
  Gates use the clocks of the questions they check, including when
  the main run has constant traffic.

- Time questions can roll out attribute changes in stages, pause on
  unhealthy targets and roll back through a maintenance plan. Runs record
  installations, interruptions and failures tied to installed values.
  Health events name newly affected targets and those counted as sick.
  See [campaigns](docs/reference.md#campaigns).
- Plans can limit simultaneous jobs with `max_parallel`, check `require`
  before starting and use `phases: []` for work that leaves traffic up.

### Fixed

- Traffic that left a tunnel and came back to the router where the tunnel ends
  or starts is lost there, as traffic outside tunnels is. Sim let it go on, so
  in 0.3.0 a `loss_over_time` question with a mesh could report too little loss
  and downtime, down to none, leave out `loop_intervals` and put too much load
  on the links of the loop. Ask again where traffic of a mesh can turn back
  while routers install new tables.
- A router splits all traffic to one destination together, whether it came in
  one tunnel, in several or in none. It split each part alone, so the odd units
  could all take the same next hop and change the loss.
- Traffic that leaves a tunnel gives an exact next-hop tie to the router
  whose name sorts first, as other traffic does. Renaming a link could move
  the odd unit to another path and change the loss.
- `Network.trace`, `Simulation.send` and demands in `HASH` mode follow a
  packet for as long as its TTL lasts. They stopped after 64 devices and
  reported `LOOP` even on a straight path. `LOOP` now means that a packet came
  back unchanged. The `max_hops` arguments are gone.
- A `RemoteSid` needs its `structure`. A claim without one was read as an
  uncompressed SID and put the policy down as `LOCATOR_UNKNOWN_IN_VIEW`.
- `Context.neighbors` gives an IPv6 address below `::1:0:0` its own family.
  It was listed as IPv4.

- A live repair can clear a matching drop without its gate blocking
  the recovery. The gate still checks detours and rate changes.
- A withdrawal on a down link no longer delays work. A repair that
  changes the rate of a down link no longer blocks another job's
  window when no health policy drains a group.

- A gate checks a withdrawal that shifts traffic off a dropping target.
  It skips states where the network would be the same without the work,
  including the instant the last effect ends.
- Waiting work can start as soon as a group recovers or its withdrawal
  ends, even when the first admission attempt at that instant failed.

- A gate follows withdrawals past an announced repair and stops when
  only timer differences remain. An unrelated notice no longer makes a
  replacement answer for a target that would stay down without it.

- When a shutdown check returns work to the queue, Sim includes the
  full preparation time when scheduling the next attempt.

- A group withdrawal triggered by a start can let other members start
  at the same instant, even with no later event to wake the queue.
- Gates stop checking when the effects of the work end. An unrelated
  withdrawal timer no longer makes a later demand peak block the start.

- A rollback that leaves the value unchanged no longer blocks installation
  by the current owner. A paused successor keeps its place during rollback.
- Campaign tasks keep their admission order at shutdown during a pause.
- Gate waits in later windows and waits behind running tasks now report
  the forecast time for the new wait.

- A task can start as soon as another start at the same instant clears
  its gate, even if its window closes before the next demand change.
- A maintenance gate now checks a later phase that takes another rail
  down even when the link stays up. An additional cut in that phase can
  block the work.
- Admission retries at a demand boundary shifted by a third or later
  health phase when that phase moves with the proposed start.

### Changed

- A question that Sim does not answer is refused under the rule
  `not-implemented`. It was `release-1`.
- A forwarding may write `tie_break: fewer_hops`, the default. Sim refused it.
- `netlab-sim run` writes the one version of the answers document that
  NetLab-Model reads and writes. Recompute documents of an older version.
- `run` and `netlab-sim run` refuse an installed NetLab-Model that this
  NetLab-Sim does not take. The message gives both versions and the install
  command. `pip install -U netlab-model` keeps an earlier NetLab-Sim, and such
  a run failed with an internal error.
- Runs with demand profiles reuse recent placements for identical offers
  on unchanged forwarding, with bounded storage per run.

- The time queue, repeated recomputation, random streams and work
  admission rules can run independently of the network and routing agents.

- The time calendar applies simultaneous work completions, repairs and
  new faults together before health and admission decisions.
- Fluid placement now records the first traffic share directly and sums
  subsequent shares where paths meet.
- Each time run uses its own demand draw throughout the run. The same
  whole units feed delivery, loss and forwarding captures.
- Model time questions use group `health` policies in place of
  `mitigation_time`. A continuous violation can span several causes.
  Runs report unhealthy intervals, withdrawals and the first broken bounds.
- Maintenance uses phases, periodic windows and shared domain limits.
  Unordered contention stops a run as `disputed`. The result separates
  pending work from tasks that started but did not finish. Runs that stop
  early report such tasks at the end of coverage too.
- A gate can require group health, also where a group breaks only from
  several works at once. Static checks now receive the distinct
  projected cases in `GateRequest.states` and identify each blocking check
  by its projected time. See [maintenance and gates](docs/reference.md#maintenance-and-gates).
- `GateRequest` no longer has `candidate_case` and `candidate_effect`. Ask
  each question on every case in `states` in place of `candidate_case`,
  passing its instant as `at`. The proposed task and its phases remain in
  `candidate`. A gate callback written for 0.3.0 needs this change.
- `event_budget` no longer counts timers, deliveries and maintenance
  deadlines that were cancelled before their time. A run under a budget can
  cover more of its horizon.
  Runs that stay within the budget give the same answers.
- The internal study executor (`netlab_sim._study`) and its own failure
  and maintenance types are gone. Time questions never used them.

### Removed

- Arguments and fields that were accepted and changed nothing:
  `rib_client(distance=)`, `Nexthop.onlink`, `Route.tag`, `Route.attrs`,
  `Route.table`, `ResolutionPolicy.resolve_via_drop`, `member_delay_down`,
  `risk_groups`, `Locator.algorithm`, and `protocol_origin` and `originator`
  of `ClientProfile`. The fields of the same name on `CandidatePath` stay.
- `LiteralSid(address)` is the one form of a literal segment; a bare number is
  refused. `PolicyState.first_valid` is gone: it always equalled `basic_valid`.
- `Simulation(settle_delay=)` and `EventBus.next`.
- `Context.lookup`. `Context.installed` gives the same answer for a key.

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
