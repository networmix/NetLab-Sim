# Roadmap

This page is for maintainers. It is the rolling product roadmap and the only
place that records the state of planned work: what each slice of work is, what
it needs first, whether its contract is ready and whether it is implemented.
The user documentation
([README](../README.md) and [reference](reference.md)) describes what the
code does today. The [design](design/README.md) specifies the remaining
behaviour. Each row cites what is already available.

## Goal

NetLab-Sim runs single-area Open/R and BGP agents in time questions. A BGP
domain can contain several ASes, each with its own intra-AS topology and
tunnel placement. Model Open/R more closely and follow the BGP RFCs, using
modern FRR behaviour where the RFCs leave room. Both protocols use the existing
agent contract and its model access rules. The agents need stable storage
and change certificates for large tables, zero-commit publication, recursive
resolution for protocol routes, a persistent FIB with asynchronous
programming acknowledgements, per-node settings, route policy and a common
protocol toolkit. Integration scenarios check these together.

## Boundaries

- The plan adds behaviour. Scenarios a slice does not affect keep the
  behaviour the [README](../README.md) and [reference](reference.md) describe.
  A slice may change an existing answer only as its contract states: to
  correct a demonstrated defect, with the reproducer reviewed (the resolver
  [examples](design/protocols.md#two-separating-examples)), or as a documented
  interface change with its intended differences reviewed (for example, X's
  group timeline events).
- Contracts live in [docs/design](design/README.md). This page holds order and
  state, not requirements.
- Functional and performance gates are separate for every protocol slice.
- Items listed under [Deferred](#deferred) are not
  scheduled.

## Status values

**Contract**

- `pending`: the item needs a reviewed design before work starts; the link names the current source.
- `ready`: the linked design holds a reviewed contract for the item.
- `not needed`: the Work cell states the change completely.
- `—`: delivered before this roadmap; the code and user documentation define the behaviour.

**Implementation**

- `planned`: none of the item is in the product.
- `partly implemented`: part of it is; the evidence names which part.
- `implemented`: the item is in the product.

## Maintaining the roadmap

- One row per planned item. IDs never change and are never reused; a split gets new IDs and the old one leaves the
  table. A need in another repository is written `<repository>:<ID>`.
- A row changes in the commit that changes its item: its scope, its needs, its contract or its implementation. Its
  evidence names in-repository witnesses (tests, documents, reports); a row never names the commit that changes it.
- An implemented row may leave the table once a release has shipped it and no row needs it; the repository's changelog
  or its dated history reports keep it.
- Status words live only on this page. Designs state requirements; the changelog or the dated history reports say what
  shipped.
  When this page and a design disagree on order or needs, this page wins; on behaviour, the design wins.
- The page records product facts, not how the work is run: an effort's plans, reviews and CI results stay in its own
  records.
- An item moves from Deferred to Planned on the maintainer's decision, and gets its ID then.

## Planned

| ID | Work | Needs | Contract | Implementation | Evidence |
|---|---|---|---|---|---|
| SM-3 | Roll out attribute and link capacity changes in stages, react to value-dependent failures and restore previous installations | – | not needed | implemented | [Campaigns](reference.md#campaigns), [campaign clock](../tests/test_campaigns.py), [time questions](../tests/adapters/test_campaign_questions.py) and [link capacity](../tests/adapters/test_capacity_questions.py) |
| SM-4 | Apply changing offers and check admission against demand schedules and announced outages | – | not needed | implemented | [Demand over time](reference.md#demand-over-time), [gates](reference.md#what-a-gate-checks) and [timed demand tests](../tests/adapters/test_world_changes.py) |
| S-6 | Run single-area Open/R in time questions, alone and as the IGP for BGP | NetLab-Model:M-21 | not needed | implemented | [Shipped in 0.3.0](../CHANGELOG.md#030---2026-12-23). [Model settings](reference.md#openr-in-a-model) and [time questions](../tests/adapters/test_open_r_questions.py). |
| ST15 | Collect load and capacity for selected link directions over the covered intervals of a time run, forwarding-loop intervals and loss by location, cause and priority. Bound the total size of the series in a question. | NetLab-Model:M-18 | ready ([Time load series](https://github.com/networmix/NetLab-Model/blob/v0.5.0/docs/design/time-load-series.md)) | implemented | [Direction load series and 16 MiB limit](reference.md#direction-load-series), [load tests](../tests/adapters/test_time_load_series.py) and [loss tests](../tests/adapters/test_time_loss_series.py). The limit was to be chosen from peak memory, run time and growth over repeated runs on a national backbone model (6,766 directions, explicit `units.resolution`). This repository holds no record of that measurement. |
| S1a | `PMap` changed-key certificate | – | [pending](design/protocols.md#s1a-and-s1b-certificates-and-packed-tables) | planned | |
| S1b | `PackedTable`, append-only first version, and its index gate | – | [pending](design/protocols.md#s1a-and-s1b-certificates-and-packed-tables) | planned | |
| F0 | Additive contract records: commands, views, persistent state, RIB feed, `RowNotice`, NHT modes, transport options, settings root field with delta, labels, packed-table and programming record types, records F1 and F2 share | – | [pending](design/protocols.md#f0-contract-additions) | partly implemented | [Per-node profiles](design/protocols.md#per-node-client-profiles), [agent records](../netlab_sim/_model/contracts.py), [runtime tests](../tests/runtime/test_agents.py) and [exact clocks](../tests/runtime/test_protocol_delays.py) are in use. The settings root and delta, route feed, programming results and other additive records remain. |
| C6 | Zero-commit publication and off-tree runtime bookkeeping | F0 | [pending](design/protocols.md#c6-zero-commit-publication) | planned | [An idle agent run still replaces the root](design/protocols.md#current-behaviour). Timers, inboxes and subscriptions already have off-tree storage. |
| F1a | Extend order-independent resolution and its per-leg cycle rule to protocol routes | F0 | [pending](design/protocols.md#f1a-order-independent-resolver) | partly implemented | [Path enumeration](../tests/model/test_recursive_resolution.py) and [fingerprints](../tests/test_fingerprints.py) cover row outcomes, adjacencies, policy selection, NHT and pending installation, including groups with discard, receive or local SID actions. Extend those checks to protocol routes after F0. [`RibState.__len__`](../netlab_sim/_model/routing.py) still sums shard lengths. Measure the cost of repeated size queries at scale. |
| F2a | Delivery of F0 records: commands, configuration, views, change keys | F0, C6 | [pending](design/protocols.md#pending-contracts) | planned | [Runtime context](../netlab_sim/_runtime/agents.py) already delivers detached local snapshots and inbox entries. Delivery of named views, commands, settings and change keys remains. |
| F3 | Transport: scoped accept identity, TTL, GTSM, wildcard listeners | F0 | [pending](design/protocols.md#pending-contracts) | planned | [Transport](../netlab_sim/_runtime/transport.py) has exact endpoints, scoped link-local paths and listeners. The scoped accept table, wildcard precedence, path hop limits and GTSM remain. |
| F4 | Domain-scoped oracle IGP, materialized | F0 | [pending](design/protocols.md#pending-contracts) | partly implemented | [Flow-scoped transit and local SPF timing](design/routing-domains.md) with [native witnesses](../tests/runtime/test_routing_domains.py). [Ports outside the IGP](../tests/runtime/test_protocol_delays.py) still carry neighbour messages and explicit traffic. BGP has per-AS IGP paths within one model routing domain. Protocol underlay isolation and per-instance clients remain. |
| F5 | Protocol toolkit: SPF, timers on a shared persistent priority structure, route operations, sizes, references, test harness | – | [pending](design/protocols.md#f5-protocol-toolkit) | planned | |
| F7a | Settings: schema, dialects and profiles as data, device layer, transaction and action plan, root delta, minimal provenance | F0 | [pending](design/protocols.md#pending-contracts) | planned | |
| RP1 | Route-policy language and evaluator | F0, F7a | [pending](design/routing-policy.md) | planned | [Model BGP settings](reference.md#bgp-in-a-model) have fixed rules for import and export. The policy language and evaluator remain. |
| X | F1b + F2b + F8: persistent packed FIB with group versions; RIB submission boundary; RIB feed and owner notifications; NHT installed mode; programming contract with ERROR completion and sync completion | S1a, S1b, F1a, F2a | [pending](design/protocols.md#pending-contracts) | planned | [Timed FIB windows](../tests/runtime/test_fib_window.py) already separate computed and installed routes. Packed groups with independently acknowledged versions, feeds, installed-mode NHT and sync results remain. |
| F1c | Incremental resolution with the full resolver as oracle | X, design gate | [pending](design/protocols.md#pending-contracts) | planned | |
| F2c | Runtime scale: lazy context, per-client identity notifications, admission via S1a | F2a, S1a; performance exit after X | [pending](design/protocols.md#pending-contracts) | planned | |
| RP3 | RIB admission with retained submissions; candidate-next-hop activation filter per original next hop; `nht` resolution scope | X, RP1 | [pending](design/routing-policy.md) | planned | |
| RP4 | Forwarding-scope resolution filter; `FIB_INSTALL` exclusion | F1c, X, RP1 | [pending](design/routing-policy.md) | planned | |
| A1 | Lazy analytical forwarding query | F4, X | [pending](design/protocols.md#pending-contracts) | planned | |
| F7b | Group selectors, presets, `explain`, generated settings docs | F7a | [pending](design/protocols.md#pending-contracts) | planned | |
| OR1 | Open/R Spark and the agent shell | F0, F2a, F5, F7a | [pending](design/protocols.md#pending-contracts) | partly implemented | [Open/R tests](../tests/agents/test_open_r.py). Reflected discovery and heartbeat expiry. Full negotiation and GR remain. |
| OR2 | LinkMonitor and KvStore | OR1 | [pending](design/protocols.md#pending-contracts) | partly implemented | [Open/R agent tests](../tests/agents/test_open_r.py) and [time questions](../tests/adapters/test_open_r_questions.py). Port backoff on observed transitions, independent detection and parallel link selection by each peer, initial port state on restart, immediate publication on neighbour loss and reliable neighbour sync. TTL and flood limits remain. |
| OR3 | Decision, PrefixManager, Fib with sync completion | OR2, X | [pending](design/protocols.md#pending-contracts) | partly implemented | [Open/R tests](../tests/agents/test_open_r.py) cover bidirectional SPF, debounce and delayed removal of both loopbacks. [Installation tests](../tests/adapters/test_open_r_questions.py) cover withdrawals and returns. Full prefix selection and sync acknowledgement remain. |
| OR4 | Multi-area | OR3 | [pending](design/protocols.md#pending-contracts) | planned | |
| OR5 | Drain, overload, RIB-feed injection | OR4, RP1 | [pending](design/protocols.md#pending-contracts) | partly implemented | [Open/R time questions](../tests/adapters/test_open_r_questions.py). Static metric increments for soft drains. Overload and injection remain. |
| OR6 | Passport, study integration, learned SR | OR4, OR5; performance exit F1c, F2c | [pending](design/protocols.md#pending-contracts) | partly implemented | [Time questions](../tests/adapters/test_open_r_questions.py) use single-area Open/R alone or under BGP, with [agent tests](../tests/agents/test_open_r.py) for native Open/R. [Tunnel questions](../tests/adapters/test_tunnel_questions.py) run controller placement over Open/R. Multi-area study integration, the scale passport and learned SR remain. |
| BG1 | BGP types, AS_PATH, peers, settings fragment | F5, F7a | [pending](design/protocols.md#pending-contracts) | partly implemented | [Native BGP](reference.md#bgp) has peer records, AS_PATH, LOCAL_PREF and next hop, exercised by the [agent tests](../tests/agents/test_bgp.py). The model binds a narrower set of attributes. The full attribute set and settings fragment remain. |
| BG2 | Sessions and FSM; a session-only NHT registration in `rib` mode for connect gating until the installed mode lands in X | BG1, F2a, F3 | [pending](design/protocols.md#pending-contracts) | partly implemented | [Agent sessions](../tests/agents/test_bgp.py) and [time questions](../tests/adapters/test_bgp_questions.py) cover two-sided open, one connection, Cease and restart. iBGP opens after both loopback paths exist. An open session waits through path loss. Hold and retry timers, the full FSM, OPEN identifier comparison and the session-only NHT registration remain. |
| BG3 | Inbound, next hops and path tracking, the `frr` and `rfc4271` decision flavors, Loc-RIB on `PackedTable` with stable path slots, install; differential source fixtures | BG2, X, F4, RP1, S1b; performance exit F1c, F2c | [pending](design/protocols.md#pending-contracts) | partly implemented | NetGraph uses the [shared selection rules](reference.md#shared-bgp-rules), including the `allowas_in` limit on internal and external paths. [Agent tests](../tests/agents/test_bgp.py) cover preference through IGP cost, multipath and next-hop tracking. [Time questions](../tests/adapters/test_open_r_questions.py) distinguish local repair, IGP route changes and BGP decisions. MED, ORIGIN, complete decision flavors, policy and packed paths remain. |
| BG4 | Outbound, policy hooks, MRAI, gate profiles, origination | BG3; performance exit F1c, F2c | [pending](design/protocols.md#pending-contracts) | partly implemented | NetGraph uses the [shared advertisement rules](reference.md#shared-bgp-rules). [Agent tests](../tests/agents/test_bgp.py) cover best paths, withdrawals and drain prepends. [Time tests](../tests/adapters/test_bgp_questions.py) cover the effect of `ebgp_export: own` on transit. General policy hooks, MRAI, gate profiles and wider origination remain. |
| BG5 | Route reflection | BG4 | [pending](design/protocols.md#pending-contracts) | planned | |
| BG6 | Confederations | BG4 | [pending](design/protocols.md#pending-contracts) | planned | |
| BG7 | Conformance, FRR adapter and route-policy interfaces, differential lane | BG5, BG6 | [pending](design/protocols.md#pending-contracts) | planned | |
| IX | Integration scenarios | OR6, BG7, RP4, A1, F7b | [pending](design/protocols.md#pending-contracts) | partly implemented | [Time questions](../tests/adapters/test_open_r_questions.py) exercise BGP over one Open/R area. [Tunnel questions](../tests/adapters/test_tunnel_questions.py) cover placement within several ASes under a common controller clock. Other deployment shapes and the full integration suite remain. |

## Milestones

These milestones track the remaining protocol contracts and their acceptance gates.

- **M0**: F0, F5. Open: the remaining F0 records and F5.
- **M1**: S1a, the S1b gate, C6, F1a, F2a, F3, F4, F7a, RP1.
- **M2**: X, then F1c, F2c, RP3, A1.
- **M3**: OR1–OR3, BG1–BG3.
- **M4**: OR4–OR5, BG4–BG6, RP4, F7b.
- **M5**: OR6, BG7, IX.
- **M6**: user documentation and final review.

Design reviews run after M0 and M1 together, after X, after M3 and at the
end. Route-policy work maps onto
these slices as stated in [routing-policy](design/routing-policy.md#slices).

## Landing rules

- S1a and S1b each start by writing their gate. Consumers of `PackedTable` and
  of zero-commit publication merge only after the corresponding gate passes.
- F0's additive records can land early. The listener, recursive-resolution,
  programming, sync and packed-table records are frozen only after the
  [identity, publication, resolver and programming obligations](design/protocols.md#f0-contract-additions)
  are in their signatures.
- C6 starts with its publication-seam design and tests. F3, F4, F5 and F7a do
  not wait for `PackedTable`.
- S1a and S1b change the same state layer and land as one coordinated series,
  not as independent parallel edits. Among the protocol slices, C6 alone
  changes the agent publication path in `netlab_sim/_runtime/agents.py`,
  `netlab_sim/_runtime/pipeline.py` and `netlab_sim/_model/network.py` and the
  runtime receipt events.
- F0 owns the root settings-delta integration; F7a owns settings resolution and
  the action planner.
- X lands as one change against one reviewed storage and programming contract:
  `routing.py`, `lpm.py`, `nht.py`, `derive.py`, `forwarding.py` (in
  `netlab_sim/_model/`) and `netlab_sim/_runtime/timeline.py` change together.
  F2c depends on S1a and F2a. Its performance check follows X.
- BG2 owns the temporary `rib`-mode session registration; BG3 owns path
  tracking.

## Deferred

Not scheduled. One entry per item: what it is, and why it is not scheduled or what would make it worth doing.

The four delivery and warm-start profiles below were measured while 0.4.0 was prepared in December 2026.

- **Recompute delivery only for affected traffic.** In studies of five runs each with 1,406 demands and one worker,
  [`Network._placement`](../netlab_sim/_model/network.py) used 36% of command CPU with Open/R and 28% with
  shortest paths. These are upper bounds for all placement work. The 24 and 17 calls can include cache hits.
  First count misses in [`derive_placement`](../netlab_sim/_model/flows.py), which checks dependencies and
  reuses results by class. Try one changed link, including all classes that compete for capacity downstream.
  Compare delivered units, loads, loss causes, event times and convergence with full replay at every event
  before tracking more dependencies.
- **Translate an installed plan once.** In the same Open/R and shortest-path studies, `_installed_losses`
  used 5.7% and 4.9% of command CPU. About 3.5% and 3.7% of all CPU samples were in `_installed_table`, the
  upper bound on the savings from eliminating translation alone. [Native replay](../netlab_sim/_model/flows.py)
  shares tables within one call. First count identical plans across calls. Keep translated columns for the
  lifetime of an unchanged plan and edge numbering only, with current offers and capacities on each replay.
  Check integer limits, loss attribution and convergence diagnostics against the Python solver and measure
  retained memory.
- **Batch delivery along paths supplied by the controller.** With three meshes, four single failures and the
  healthy run, placement used 51% of command CPU with one worker. About 47% of all CPU samples included
  `_plan` or `walk_class` across all traffic. The portion that batching can save still needs measurement.
  All 18 calls to `_installed_losses` skipped native replay. Start with fluid demands with identical steering
  and share their walk while the path stays installed. Preserve each tunnel and LSP identity, switchover timing,
  shared capacity, loss causes and convergence. Compare every transition, including a failure during
  installation, before widening [native replay](../netlab_sim/_model/flows.py).
- **Share a warm start between processes.** In 17 Open/R runs, one process warmed once in 1.73 CPU seconds.
  Four processes warmed four times in 7.17 of 40.9 command CPU seconds. Keeping one warm-up at the same cost
  could save about 13% of parallel CPU before transfer costs. Start with the checkpoint kept by
  [`TimeRuns`](../netlab_sim/frontend.py) for identical flows and a repeatable controller. Measure transfer time
  and peak memory against warming locally. Restrict reuse to matching requests, restorable agents and settled
  controllers. Compare isolated restores in different orders with cold runs for pending events, clock, random
  draws, delivery and recovery. Warm locally when a checkpoint cannot be shared.

- **Protection of tunnels in model time studies.** A head could move traffic off a tunnel broken further along. Sim
  refuses the model's `switchover: true` with `R: NetLab-Sim does not implement switchover: true at the head of a mesh`
  for head `R`. Midpoint protection needs a field for a preinstalled backup at the point of failure.
  Add either when a study needs to compare its recovery with waiting for the controller. [Tunnel questions](../tests/adapters/test_tunnel_questions.py).
- **Controller observations and router programming.** Recovery records the cycle, read, answer-ready and
  installation times and the first and last new events. Record the exact observations it consumed, when a router
  began programming and how much time it waited for intermediate routers or a superseding answer when a study
  needs that breakdown. [Tunnel controller](reference.md#tunnels-and-their-controller).
- **Maintenance beside tunnels.** Time questions with meshes support maintenance using Open/R, including
  soft drains. With `shortest_paths` the adapter refuses the plan. For `work` it says
  `work: maintenance beside meshes needs Open/R as the IGP: write routing: open_r, or igp: open_r under routing: bgp`.
  Add a gate that waits for every tunnel to leave the link before work starts.
  [Tunnel questions](../tests/adapters/test_tunnel_questions.py).
- **Recovery paths during an Open/R router restart.** In a run with a 4 ms SPF delay, a head went down at
  20 ms and returned at 29 ms. Its retained IPv6 FIB carried two 3 Gb/s demands on the old tunnel until 33 ms. The recovery walk
  reported `no_route` over 29–33 ms because the controller had already withdrawn the group. Derive recovery
  paths from the installed policy programs while they can still forward after a controller withdrawal.
  [Recovery reader](../netlab_sim/_recovery.py) and [tunnel groups](../netlab_sim/_tunnels.py).
- **Several routing domains in model time studies.** BGP keeps IGP paths and tunnel placement inside each AS of
  one routing domain. The ASes share the chosen IGP mode and the controller's period, delay and phase.
  [`ModelNetwork._routing`](../netlab_sim/_adapter.py) refuses two shortest-path domains `left` and `right` with
  `NetLab-Sim supports one routing domain. Found left, right`. The engine already scopes transit and SPF timing.
  Groups used only for maintenance limits or failures do not count. Start when a study needs distinct routing
  instances, timers or controllers in one question. F4 covers the remaining engine isolation. The model must
  also accept meshes from several domains. It refuses meshes in `far` and `net` with
  `Time questions use the meshes of one domain. Found far, net`.
  [Routing domains](design/routing-domains.md) and [adapter checks](../tests/adapters/test_model_frontend.py).
- **Route reflectors in model time studies.** The model derives a full iBGP mesh. After BG5, add a model field
  for reflectors and their clients when a study needs to see how reflection hides paths or changes recovery time.
  [BGP sessions](reference.md#bgp-in-a-model).
- **End of an internal BGP session without a path.** The [BGP agent](../netlab_sim/_agents/bgp.py) waits for
  the loopback path to return. If both directions fail, the learned next hop becomes unreachable. Losing just
  the return path leaves learned routes usable at the router that can still reach its peer. For example, with
  `igp: shortest_paths`, give A and B one one-way link each and put X in another AS behind B. After the B→A
  link fails, Sim still delivers 80 Gb/s from A to X and a NetGraph placement delivers zero. Add a model-bound
  hold timer and withdraw learned paths on expiry when a study needs this transition. External port loss already
  tears down its session. [BGP sessions](reference.md#bgp-in-a-model).
- **Cost of Open/R agents.** Measure cold start separately from repeat runs when a study needs hundreds
  of routers. On a ring with links to the next and seventh routers, a 3 s horizon and one link cut, Sim 0.4.0 took
  2.60–2.66 s with `open_r` and 0.63–0.66 s with `shortest_paths` at 100 routers and 200 links. At 48
  routers and 96 links it took 0.80–0.89 s and 0.19 s, respectively (wall time, two invocations per setting,
  Apple silicon, Python 3.13.18). In an earlier 48-router profile measured while 0.4.0 was prepared, warm-up
  took most of the run and [`validate_immutable`](../netlab_sim/_model/state.py) accounted for over half of
  sampled time. Scalar checks now have a fast path and consecutive runs with matching offers can reuse a
  settled start. Separate those costs in a fresh profile before choosing work. C6 covers zero-commit publication.
  [Warm-start tests](../tests/adapters/test_warm_start.py).
- **SRv6 authored in a model.** Start when a study needs model fields for locators, SIDs, policies and steering.
  Bind those fields in the model and translate them into the native [SRv6 model](../netlab_sim/_model/srv6.py).
- **Pinned forwarding in model time studies.** The model binds routes and supports for static forwarding.
  Start when a study needs those pins during timed faults. Define what stays pinned across cases and use
  that contract in the time request. [Supported routing](reference.md#supported-routing).
- **Per-demand exclusions in model time studies.** The model refuses `exclude` with
  `Time questions cannot use exclude on demand 'd'` for demand `d`. When a study needs to keep a class off
  named routers, links or directions, extend the per-flow scopes of barred routers.
  [IGP](../netlab_sim/_model/igp.py) and [routing scopes](../netlab_sim/_model/domains.py).
- **Multi-end combined demand in model time studies.** A combined demand with one leaf on each end runs as a
  pair. A larger `combine` gets `write mode: pairwise to replay a demand with several leaves on one end`.
  Static placement understands a shared pool. When a time study needs a pooled source or destination, bind it
  as one pool so offer and loss follow changing membership across cases.
  [Adapter checks](../tests/adapters/test_model_frontend.py).
- **Standalone programmable simulator.** The [public interface](../README.md) answers model questions and
  exposes the shared BGP rules. When users need experiments the model language cannot describe, design a
  stable way to build networks and schedule failures without a model document, using the event engine,
  native SRv6 and protocol agents.
- **F6, downstream invalidation narrowed by FIB diffs.** Use the changes to installed forwarding from X to
  narrow dependent recomputation when profiles show broad scans dominate.
  [source](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#f6-downstream-invalidation-measured-optional).
- **Route policy beyond RP1, RP3 and RP4.** The canonical JSON codec, full vendor CLI, universal compiler,
  policy-driven packet forwarding, route leaking, VPN features, general regular expressions and a YANG
  server require separate contracts when a deployment needs them.
  [Route-policy design](design/routing-policy.md#outside-the-first-delivery).
- **Programming beyond X.** Model the `effective` gate profile, stochastic programming capacity or lost
  completions when a study needs to replay those BGP behaviours.
  [Programming contract](design/protocols.md#programming-sync-and-feeds).
- **BGP beyond BG7.** Add `cisco-ios` and `junos` decision flavors, add-path, graceful restart with EoR
  and update-delay, BFD, link-bandwidth UCMP, aggregates, dynamic neighbours and listen ranges, SR color
  steering, SRv6 services or optimal route reflection when a deployment depends on them.
  [Native BGP](reference.md#bgp) and [source](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#10-deferred-named-extension-points).
- **Open/R beyond OR6.** Add KSP2 and UCMP, the RIB policy API or an RTT step detector when a study needs
  those choices or their effects on recovery. [Native Open/R](reference.md#openr).
- **Shared protocol performance.** Model control-plane CPU when a study needs protocol contention. Add
  incremental SPF or native protocol kernels when profiles of the agents show that their routing work
  limits study size. [Protocol toolkit](design/protocols.md#f5-protocol-toolkit).
- **Network layer.** Add resilient hashing, nested B6, REPLACE-C-SID, multi-client BSIDs, VRFs, in-band
  transport or `loop_model=AMPLIFY` when a study needs their forwarding behaviour. Full runtime checkpoints
  would let a study resume mid-run with pending work. Warm starts currently save a settled state.
  [Native limits](reference.md#limits), [checkpoint](../netlab_sim/_runtime/checkpoint.py) and [source](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/network-layer-r17.md#gates-and-phases).
- **Publishing trigger instructions.** When preparing the release guide, explain that the workflow publishes
  on a published GitHub release and can be dispatched manually to Test PyPI. Explain the distinction
  between creating a tag and publishing its release.
  [Publish workflow](../.github/workflows/publish.yml).
