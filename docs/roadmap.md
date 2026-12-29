# Roadmap

This page is for maintainers. It is the rolling product roadmap and the only
place that records the state of planned work: what each slice of work is, what
it needs first, whether its contract is ready and whether it is implemented.
The user documentation
([README](../README.md) and [reference](reference.md)) describes what the
code does today. The future behaviour that this plan builds is specified in
[docs/design](design/README.md); nothing on those pages is available until its
row here says so.

## Goal

NetLab-Sim gets a faithful Open/R IGP and a BGP that follows the RFCs first
and modern FRR where the RFCs leave room. Both run as protocol agents on the
existing agent contract, with no privileged path into the model. They share a
foundation: stable storage and change certificates for large tables, agent
runs that publish nothing when nothing changed, an order-independent recursive
resolver, a persistent FIB with an asynchronous programming contract, a
per-node settings system, one route-policy language with its device hooks, and
a protocol toolkit. Integration scenarios combine the IGP and BGP in the
deployment shapes the design names.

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
| SM-3 | Roll out attribute and link capacity changes in stages, react to value-dependent failures and restore previous installations | – | [Campaigns](reference.md#campaigns) | implemented | [Campaign clock tests](../tests/test_campaigns.py), [time questions](../tests/adapters/test_campaign_questions.py) and [link capacity](../tests/adapters/test_capacity_questions.py) |
| SM-4 | Apply changing offers and check admission against demand schedules and announced outages | – | [Demand over time](reference.md#demand-over-time) | implemented | [Timed demand tests](../tests/adapters/test_world_changes.py) |
| S-6 | Run single-area Open/R in time questions, alone and as the IGP for BGP. | NetLab-Model:M-21 | [Open/R in a model](reference.md#openr-in-a-model) | implemented | [Time questions](../tests/adapters/test_open_r_questions.py) |
| ST15 | Collect the load and capacity of selected link directions over the covered intervals of a time run, and intervals with a forwarding loop. Include loss by direction or router, cause and priority. On a time model derived from the national backbone design (6,766 directions) with an explicit `units.resolution`, measure peak memory, run time and growth over repeated runs, and choose the collection limit from them. | NetLab-Model:M-18 | ready ([Time load series](https://github.com/networmix/NetLab-Model/blob/v0.5.0/docs/design/time-load-series.md)) | implemented | [Direction load series](reference.md#direction-load-series), [load tests](../tests/adapters/test_time_load_series.py), [loss tests](../tests/adapters/test_time_loss_series.py). |
| S1a | `PMap` changed-key certificate | – | [pending](design/protocols.md#s1a-and-s1b-certificates-and-packed-tables) | planned | |
| S1b | `PackedTable`, append-only first version, and its index gate | – | [pending](design/protocols.md#s1a-and-s1b-certificates-and-packed-tables) | planned | |
| F0 | Additive contract records: commands, views, persistent state, RIB feed, `RowNotice`, NHT modes, transport options, settings root field with delta, labels, packed-table and programming record types, records F1 and F2 share | – | [pending](design/protocols.md#f0-contract-additions) | partly implemented | [Per-node client profiles](design/protocols.md#per-node-client-profiles) and [agent regression](../tests/runtime/test_agents.py). Agents run on [exact clocks](../tests/runtime/test_protocol_delays.py). |
| C6 | Zero-commit publication and off-tree runtime bookkeeping | F0 | [pending](design/protocols.md#c6-zero-commit-publication) | planned | Known gap: [an idle agent run still commits](design/protocols.md#current-behaviour) |
| F1a | Extend order-independent resolution and its per-leg cycle rule to protocol routes | F0 | [pending](design/protocols.md#f1a-order-independent-resolver) | partly implemented | [Path enumeration](../tests/model/test_recursive_resolution.py) and [extended fingerprints](../tests/test_fingerprints.py) cover existing inputs, including row outcomes, adjacencies, policy selection, NHT and pending installation. The row outcomes also cover groups with discard, receive and local SID actions. Extend the checks to protocol routes after F0. The cost of repeated RIB size queries remains a scale question. |
| F2a | Delivery of F0 records: commands, configuration, views, change keys | F0, C6 | [pending](design/protocols.md#pending-contracts) | planned | |
| F3 | Transport: scoped accept identity, TTL, GTSM, wildcard listeners | F0 | [pending](design/protocols.md#pending-contracts) | planned | |
| F4 | Domain-scoped oracle IGP, materialized | F0 | [pending](design/protocols.md#pending-contracts) | partly implemented | [Flow-scoped transit and local SPF timing](design/routing-domains.md) with [native witnesses](../tests/runtime/test_routing_domains.py). [Ports outside the IGP](../tests/runtime/test_protocol_delays.py) are available. Protocol underlay isolation and per-instance clients remain. |
| F5 | Protocol toolkit: SPF, timers on a shared persistent priority structure, route operations, sizes, references, test harness | – | [pending](design/protocols.md#f5-protocol-toolkit) | planned | |
| F7a | Settings: schema, dialects and profiles as data, device layer, transaction and action plan, root delta, minimal provenance | F0 | [pending](design/protocols.md#pending-contracts) | planned | |
| RP1 | Route-policy language and evaluator | F0, F7a | [pending](design/routing-policy.md) | planned | |
| X | F1b + F2b + F8: persistent packed FIB with group versions; RIB submission boundary; RIB feed and owner notifications; NHT installed mode; programming contract with ERROR completion and sync completion | S1a, S1b, F1a, F2a | [pending](design/protocols.md#pending-contracts) | planned | |
| F1c | Incremental resolution with the full resolver as oracle | X, design gate | [pending](design/protocols.md#pending-contracts) | planned | |
| F2c | Runtime scale: lazy context, per-client identity notifications, admission via S1a | F2a, S1a; performance exit after X | [pending](design/protocols.md#pending-contracts) | planned | |
| RP3 | RIB admission with retained submissions; candidate-next-hop activation filter per original next hop; `nht` resolution scope | X, RP1 | [pending](design/routing-policy.md) | planned | |
| RP4 | Forwarding-scope resolution filter; `FIB_INSTALL` exclusion | F1c, X, RP1 | [pending](design/routing-policy.md) | planned | |
| A1 | Lazy analytical forwarding query | F4, X | [pending](design/protocols.md#pending-contracts) | planned | |
| F7b | Group selectors, presets, `explain`, generated settings docs | F7a | [pending](design/protocols.md#pending-contracts) | planned | |
| OR1 | Open/R Spark and the agent shell | F0, F2a, F5, F7a | [pending](design/protocols.md#pending-contracts) | partly implemented | [Open/R tests](../tests/agents/test_open_r.py). Reflected discovery and heartbeat expiry. Full negotiation and GR remain. |
| OR2 | LinkMonitor and KvStore | OR1 | [pending](design/protocols.md#pending-contracts) | partly implemented | [Open/R tests](../tests/agents/test_open_r.py). Port backoff on observed transitions, independent detection and parallel link selection by each peer, initial port state on restart, immediate publication on neighbour loss and reliable neighbour sync. TTL and flood limits remain. |
| OR3 | Decision, PrefixManager, Fib with sync completion | OR2, X | [pending](design/protocols.md#pending-contracts) | partly implemented | [Open/R tests](../tests/agents/test_open_r.py). Bidirectional SPF, debounce and delayed removal for both loopbacks. [Installation tests](../tests/adapters/test_open_r_questions.py) cover withdrawals and port returns. Full prefix selection and sync acknowledgement remain. |
| OR4 | Multi-area | OR3 | [pending](design/protocols.md#pending-contracts) | planned | |
| OR5 | Drain, overload, RIB-feed injection | OR4, RP1 | [pending](design/protocols.md#pending-contracts) | partly implemented | [Open/R tests](../tests/agents/test_open_r.py). Static metric increments for soft drains. Overload and injection remain. |
| OR6 | Passport, study integration, learned SR | OR4, OR5; performance exit F1c, F2c | [pending](design/protocols.md#pending-contracts) | partly implemented | [Open/R tests](../tests/agents/test_open_r.py). Single-area time questions. Scale passport and learned SR remain. |
| BG1 | BGP types, AS_PATH, peers, settings fragment | F5, F7a | [pending](design/protocols.md#pending-contracts) | partly implemented | [BGP](reference.md#bgp) with its [tests](../tests/agents/test_bgp.py): AS_PATH, LOCAL_PREF, next hop and peers. The other attributes and the settings fragment remain. |
| BG2 | Sessions and FSM; a session-only NHT registration in `rib` mode for connect gating until the installed mode lands in X | BG1, F2a, F3 | [pending](design/protocols.md#pending-contracts) | partly implemented | [Sessions](../tests/agents/test_bgp.py) open from both ends, keep the first connection, end with their port, send a Cease and start again. The full FSM, timers, OPEN identifier comparison and connect gating remain. |
| BG3 | Inbound, next hops and path tracking, the `frr` and `rfc4271` decision flavors, Loc-RIB on `PackedTable` with stable path slots, install; differential source fixtures | BG2, X, F4, RP1, S1b; performance exit F1c, F2c | [pending](design/protocols.md#pending-contracts) | partly implemented | The [selection rule](reference.md#shared-bgp-rules) also serves NetGraph. [Decision tests](../tests/agents/test_bgp.py) cover the order through the IGP cost, multipath and next-hop tracking. [Time questions](../tests/adapters/test_open_r_questions.py) separate local repair from IGP route changes and BGP decisions. MED, ORIGIN, the `frr` flavor, policy and packed tables remain. |
| BG4 | Outbound, policy hooks, MRAI, gate profiles, origination | BG3; performance exit F1c, F2c | [pending](design/protocols.md#pending-contracts) | partly implemented | The [export rule](reference.md#shared-bgp-rules) also serves NetGraph. [Advertisement tests](../tests/agents/test_bgp.py) cover the best path, withdrawals and path lengthening for a drain. Policy hooks, MRAI, gate profiles and origination of other prefixes remain. |
| BG5 | Route reflection | BG4 | [pending](design/protocols.md#pending-contracts) | planned | |
| BG6 | Confederations | BG4 | [pending](design/protocols.md#pending-contracts) | planned | |
| BG7 | Conformance, FRR adapter and route-policy interfaces, differential lane | BG5, BG6 | [pending](design/protocols.md#pending-contracts) | planned | |
| IX | Integration scenarios | OR6, BG7, RP4, A1, F7b | [pending](design/protocols.md#pending-contracts) | partly implemented | [Open/R tests](../tests/agents/test_open_r.py). BGP over single-area Open/R. Other combinations remain. |

## Milestones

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

- **Recompute delivery only for affected traffic.** In five runs with 1,406 demands, `Network._placement`
  accounted for 36% of command CPU with one worker with Open/R and 28% with shortest paths. Those are upper
  bounds for all placement work. The 24 and 17 calls may include cache hits. Start by counting misses in
  `derive_placement` in `netlab_sim/_model/flows.py`, which already checks dependencies and reuses class
  results. Try one changed link and include all classes competing for capacity downstream. Compare with
  full replay at every event for delivered units, loads, loss causes, event times and convergence. Extend
  reuse only if the remaining repeated work justifies tracking more dependencies.
- **Translate an installed plan once.** In the five-run Open/R and shortest-path studies, `_installed_losses`
  took 5.7% and 4.9% of command CPU. About 3.5% and 3.7% of samples were in `_installed_table`, the most
  that eliminating translation alone could save. In `netlab_sim/_model/flows.py` tables are shared within
  one call. Count identical plans across calls first, then retain columns only for the lifetime of an unchanged
  plan and edge numbering. Use current offers and capacities on every replay. Check integer limits, loss
  attribution and convergence diagnostics against the Python solver, and measure retained memory.
- **Batch delivery along paths supplied by the controller.** With three tunnel meshes and four single failures
  plus the healthy run, placement took 51% of command CPU with one worker. About 47% of samples included
  `_plan` or `walk_class` across all traffic. Only a subset can be saved. All 18 calls to `_installed_losses`
  skipped native replay. Start with fluid demands with identical steering in `netlab_sim/_model/flows.py`,
  sharing the walk while the installed path stays fixed. Preserve each tunnel's identity, switchover timing,
  shared capacity, loss causes and convergence. Compare every transition including a failure during installation
  before widening the paths accepted for replay.
- **Share a warm start between processes.** On 17 Open/R runs, one process warmed once in 1.73 CPU seconds.
  Four processes warmed four times in 7.17 of 40.9 command CPU seconds. Keeping one warm-up at the same
  cost could save about 13% of parallel CPU before transfer costs. Start with the checkpoint kept by
  `netlab_sim/frontend.py` for identical flows and a repeatable controller. Measure transfer time and peak
  memory against warming locally. Restrict reuse to matching requests, restorable agents and settled controllers.
  Compare isolated restores in different orders with cold runs for pending events, clock, random draws,
  delivery and recovery traces. Keep local warm-up when a checkpoint cannot be shared.

- **Protection of tunnels in model time studies**: a head with `switchover: true`
  that moves traffic off a tunnel broken further along, and a backup path
  installed in advance at the point of failure (primary and backup). Start when
  a study compares them with the wait for the controller. The first has its
  field in NetLab-Model, the second needs one.
- **Controller observations and router programming**. Start when a time study
  needs to identify the observations a cycle consumed or break down the time
  from the answer being ready to installation. Record when a router began
  programming and how much of the interval it spent waiting for intermediate
  routers or a superseding answer.
- **Maintenance beside tunnels** beyond Open/R soft drains: start when a
  study needs to guarantee that tunnels leave a link before work starts.
- **Recovery paths during an Open/R router restart**. The recovery reader
  takes tunnel groups from the controller, which can accept a withdrawal while
  the head is down. In an Open/R run with a 4 ms SPF delay, a head went down at
  20 ms and returned at 29 ms. Its retained IPv6 FIB kept two 3 Gb/s demands
  on the old tunnel until 33 ms, but the recovery record reported no route from
  29 ms. Fix the record by tracing installed policy programs back to tunnel
  paths while those programs can still forward, including after a withdrawal.
  See [`_recovery.py`](../netlab_sim/_recovery.py) and
  [`_tunnels.py`](../netlab_sim/_tunnels.py).
- **Several routing domains in model time studies**: a user wants regions or planes with their own
  timers, IGP and controller in one question. Planes that differ only in these can already be ASes of one
  BGP domain, each with an IGP and a controller run of its own. The adapter refuses more than one domain
  (`NetLab-Sim supports one routing domain`, [`_adapter.py`](../netlab_sim/_adapter.py)), although the
  engine already scopes transit and SPF timing ([routing domains](design/routing-domains.md)). F4 is
  the rest of the engine work. Meshes in several domains also need NetLab-Model to accept them.
- **Route reflectors in model time studies**: a user wants to see how reflection hides paths and delays
  convergence in a large AS. Sim models no reflection ([BGP](reference.md#bgp)) and NetLab-Model derives
  a full iBGP mesh. Start after BG5, with a field in NetLab-Model for reflectors and their clients.
- **End of an internal BGP session without a path**: an internal session never ends in Sim. Its
  connection has no timeout ([`_agents/bgp.py`](../netlab_sim/_agents/bgp.py)), so it waits when its path
  is lost. That does no harm if both directions are lost, since no next hop is then reachable. If a
  failure takes only the way back, the router that still reaches its peer keeps the routes that it heard
  before. Example: A and B are in one AS with a link from A to B and one from B to A, and X is behind B.
  After the second link fails, a run delivers the traffic from A to X, while a static answer loses it. It
  takes links with capacity in one direction only and `igp: shortest_paths`. A real session ends when its
  hold timer runs out. Add that end for a loss of one or both directions when users model such links; it
  needs a time in NetLab-Model.
- **Cost of Open/R agents**: a user wants time questions with Open/R on networks of hundreds of routers.
  One link cut in a ring with chords (100 routers, 200 links, 3 s horizon) takes 9.7 s with `open_r` and
  1.0 s with `shortest_paths`; 48 routers take 2.6 s and 0.26 s (Apple silicon, Python 3.13, one run each).
  At 48 routers over half of the profiled time is `validate_immutable`
  ([`_model/state.py`](../netlab_sim/_model/state.py)), which runs on every commit, and most of the run is
  the warm-up before the cut. Immutable scalar checks now take a shorter path,
  and consecutive runs with equal initial offers can share a settled start.
  C6 addresses the remaining per-run publication costs.
- **SRv6 authored in a model**: start when a study needs locators, SIDs,
  SR policies and steering authored in a model. NetLab-Model would need to
  define and bind these inputs. Sim would consume the bound configuration
  through its existing SRv6 model.
- **Pinned forwarding in model time studies**: start when a study needs a
  written route or support to remain pinned during timed faults. NetLab-Model
  already binds abstract pins for static forwarding. The time request needs
  an agreed contract for carrying those pins and what is fixed across cases.
- **Per-demand exclusions in model time studies**: start when a time study needs a demand class kept off named
  links or routers. NetLab-Model refuses `exclude` on time questions until then. Sim would extend its per-flow
  scopes of barred routers ([`_model/igp.py`](../netlab_sim/_model/igp.py),
  [`_model/domains.py`](../netlab_sim/_model/domains.py)) to excluded routers, links and directions.
- **Multi-end combined demand in model time studies**: start when a study
  needs a pooled source or destination whose active membership changes over
  time. NetLab-Model understands `combine` for static placement. The time
  request would need a bound pool and rules for tracking its offer and loss
  across cases, not a split into independent source–destination pairs.
- **Standalone programmable simulator**: a public Python interface for
  building and running networks without a NetLab-Model document: the event
  engine, the network model with SRv6, protocol agents and a way to
  schedule failures. The engine is internal. The public interface
  answers model time questions. Start when users need protocol
  experiments that the model language cannot state; it needs its own
  documented, stable interface.
- **F6**, downstream invalidation narrowed by FIB diffs: optional, only if
  integration profiles show the conservative scans dominating
  ([source](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#f6-downstream-invalidation-measured-optional)).
- **Route policy**: the canonical JSON policy codec; full vendor CLI coverage,
  a universal compiler, policy-driven packet forwarding, route leaking and VPN
  features, general regular expressions, a YANG management server
  ([routing-policy](design/routing-policy.md#outside-the-first-delivery)).
- **Programming**: the `effective` gate profile and stochastic capacity or
  lost-completion models, with BGP extensions.
- **BGP beyond BG7**: further decision flavors (`cisco-ios`, `junos`),
  add-path, graceful restart with EoR and update-delay, BFD, link-bandwidth
  UCMP, aggregates, dynamic neighbours and listen ranges, SR color steering and
  SRv6 services, optimal route reflection
  ([source](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#10-deferred-named-extension-points)).
- **Open/R**: KSP2 and UCMP, the RIB policy API, an RTT step detector model.
- **Common**: a control-plane CPU model, incremental SPF, native kernels.
- **Network layer**: resilient hashing, nested B6, REPLACE-C-SID, multi-client
  BSIDs, midpoint protection, VRFs, runtime checkpoint, in-band transport,
  `loop_model=AMPLIFY`
  ([source](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/network-layer-r17.md#gates-and-phases)).
- **Publishing trigger instructions**: document package publication from a published GitHub release and the manual Test
  PyPI path, matching `.github/workflows/publish.yml`; add this when release instructions are prepared so maintainers
  can distinguish a version tag from publication.
