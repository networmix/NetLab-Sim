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

The routing protocols depend on the simulator's stabilization work.

| ID | Work | Needs | Contract | Implementation | Evidence |
|---|---|---|---|---|---|
| IP forwarding | Native IP simulator, state tree, interfaces, static and oracle routing, recursive FIB resolution, placement and studies | – | — | implemented | [Routing tests](../tests/model/test_routing.py), [placement tests](../tests/model/test_flows.py), [study tests](../tests/runtime/test_study.py) |
| SRv6 | Native SRv6, SIDs and micro-SIDs, policies and steering, NEXT-C-SID and packet chains | – | — | implemented | [Policies](../tests/model/test_policies.py), [packet forwarding](../tests/model/test_forwarding_srv6.py), [micro-SIDs](../tests/model/test_usid.py), [controller-owned groups](../tests/model/test_tunnels.py) |
| Protocol agents | Agent contract, exact timers, directional transport, sessions, reference link-state agent and study windows | – | [Native protocol agents](reference.md#native-protocol-agents) | implemented | [Agent tests](../tests/runtime/test_agents.py), [protocol delays](../tests/runtime/test_protocol_delays.py), [reference protocol](../tests/agents/test_reference.py), [study windows](../tests/runtime/test_study_windows.py) |
| S0 | Locator and SRv6 consumer indexes, prefix masks, bounded retention and agent random streams | – | — | implemented | [Locator tests](../tests/model/test_s0_locator_consumer.py), [retention](../tests/runtime/test_timeline_retention.py), [random streams](../tests/runtime/test_prng.py) |
| ST1 | Install ready routing tables by device, keeping the original FIB deadline | – | [Native protocol agents](reference.md#native-protocol-agents), [Model time questions](reference.md#model-time-questions) | implemented | [Timer tests](../tests/runtime/test_timers.py), [FIB window](../tests/runtime/test_fib_window.py). Report [Routing timers](history/st-t-timers.md). |
| ST2 | Coalesce learned changes into a pending SPF run, with a native per-device delay | ST1 | [Model time questions](reference.md#model-time-questions) | implemented | [Timer tests](../tests/runtime/test_timers.py) and [report](history/st-t-timers.md). Domain assignments use the same per-device clock, with conflict handling covered by [routing domain tests](../tests/runtime/test_routing_domains.py). |
| ST14 | Learn failed nodes through the separate reports of their incident links | ST2 | [Model time questions](reference.md#model-time-questions) | implemented | [Timer tests](../tests/runtime/test_timers.py). Report [Routing timers](history/st-t-timers.md). |
| ST3 | Skip locally failed next hops when a usable group member remains after hard drains | ST14 | [Model time questions](reference.md#model-time-questions) | implemented | [Timer tests](../tests/runtime/test_timers.py) and [packet loss tests](../tests/runtime/test_packet_loss.py). Report [Routing timers](history/st-t-timers.md). |
| ST9 | Apply explicit fault schedules to resolved circuits | – | [Model time questions](reference.md#model-time-questions) | implemented | [Timed-effects tests](../tests/runtime/test_event_lane.py) |
| ST6 | Drop data with routing up and optionally mitigate | ST5 | [Timed effects](design/timed-effects.md) | implemented | [Timed-effects tests](../tests/runtime/test_event_lane.py) |
| ST5 | Withdraw, raise metrics or mark elements last resort over timed intervals | – | [Maintenance and gates](reference.md#maintenance-and-gates) | implemented | [Timed-effects tests](../tests/runtime/test_event_lane.py) |
| ST8 | Execute maintenance windows and limits with a caller-provided gate | ST5 | [Maintenance and gates](reference.md#maintenance-and-gates) | implemented | [Timed-effects tests](../tests/runtime/test_event_lane.py) |
| ST13 | Report study coverage and reduce peaks over covered time | – | [Model time questions](reference.md#model-time-questions) | implemented | [Study windows](../tests/runtime/test_study_windows.py) and [timed-effects tests](../tests/runtime/test_event_lane.py) |
| ST11 | Charge payload against directional capacity and report wire rates separately | – | [Traffic accounting](reference.md#traffic-accounting) | implemented | [Traffic basis tests](../tests/model/test_traffic_basis.py) and [report](history/st-f-traffic-accounting.md). |
| ST4 | Account for individual fluid loop shares and refuse replay of a looped table capture | ST11 | [Traffic accounting](reference.md#traffic-accounting) | implemented | [Loop witnesses](../tests/runtime/test_flow_lane.py) and [report](history/st-f-traffic-accounting.md). |
| ST10 | Apply whole-unit priority sharing and endpoint excusals to the installed forwarding between events | ST11, ST4 | [Traffic accounting](reference.md#traffic-accounting) | implemented | [Placement and loss witnesses](../tests/runtime/test_flow_lane.py) and [report](history/st-f-traffic-accounting.md). |
| S-1 | Adapt bound model time requests, identities, per-run demand, units and timers to native simulation | ST10 | [Model time questions](reference.md#model-time-questions) | implemented | [Model adapter tests](../tests/adapters/test_model_frontend.py), including the installed lane |
| ST12 | Return typed covered time studies and optional installed forwarding captures through the model result boundary | S-1, ST13 | [Model time questions](reference.md#model-time-questions) | implemented | [50-ms diamond](../tests/adapters/test_model_frontend.py) through a written model in seconds and milliseconds |
| SM-1 | Export a replayable forwarding capture with model identities and source offers | ST12 | [Model time questions](reference.md#model-time-questions) | implemented | [Recorded replay tests](../tests/adapters/test_model_frontend.py), including a spawned process |
| S-2 | Carry coverage and stop statuses through attached time results | ST12, SM-1 | [Model time questions](reference.md#model-time-questions) | implemented | [Health and work](../tests/adapters/test_health_questions.py) and [model adapter tests](../tests/adapters/test_model_frontend.py) |
| SM-2 | Schedule phased maintenance and group withdrawals together and project gate checks through recovery | S-1, ST8 | [Maintenance and gates](reference.md#maintenance-and-gates) | implemented | [Health and work](../tests/adapters/test_health_questions.py) and [model adapter tests](../tests/adapters/test_model_frontend.py) |
| SM-3 | Roll out attribute and link capacity changes in stages, react to value-dependent failures and restore previous installations | SM-2 | [Campaigns](reference.md#campaigns) | implemented | [Campaign clock tests](../tests/test_campaigns.py), [time questions](../tests/adapters/test_campaign_questions.py) and [link capacity](../tests/adapters/test_capacity_questions.py) |
| SM-4 | Apply changing offers and check admission against demand schedules and announced outages | SM-2 | [Demand over time](reference.md#demand-over-time) | implemented | [Timed demand tests](../tests/adapters/test_world_changes.py) |
| S-3 | Write attached time results in NetLab-Model's shared `netlab-answers/2` schema | S-2 | [Standalone command](reference.md#standalone-command) | implemented | [CLI round trips and publication tests](../tests/adapters/test_model_cli.py) |
| S-4 | Make NetLab-Model the only document input for time studies and keep native Python studies independent | S-1, S-3 | not needed | implemented | [Model-path report](history/s-4-model-entry.md) |
| S-5 | Answer model time questions in a domain with `routing: bgp`: run the BGP agent on the sessions NetLab-Model derives, settle before time zero, drain by a longer AS path and restart BGP on a router whose failure was noticed. Keep direct eBGP port updates independent of pending SPF | S-1, NetLab-Model:M-20 | [BGP in a model](reference.md#bgp-in-a-model) | implemented | [BGP question tests](../tests/adapters/test_bgp_questions.py). Uses the implemented part of BG1–BG4. Raise Sim's minimum NetLab-Model version in the Sim release after the compatible Model release. |
| S-6 | Run single-area Open/R in time questions, alone and as the IGP for BGP. | S-5, NetLab-Model:M-21 | [Open/R in a model](reference.md#openr-in-a-model) | implemented | [Time questions](../tests/adapters/test_open_r_questions.py) |
| S-7 | Answer model time questions whose demands use centralized meshes: strict SR tunnels to second loopbacks, BGP next hops that name them, and a caller-provided controller that reads the IGP and the offers on its own clock. Open/R supplies both loopbacks and the newest publications across all enabled routers, including soft drains | S-5, S-6, SRv6, NetLab-Model:M-23 | [Tunnels and their controller](reference.md#tunnels-and-their-controller) | implemented | [Tunnel question tests](../tests/adapters/test_tunnel_questions.py) |
| ST15 | Collect the load and capacity of selected link directions over the covered intervals of a time run, and intervals with a forwarding loop. Include loss by direction or router, cause and priority. On a time model derived from the national backbone design (6,766 directions) with an explicit `units.resolution`, measure peak memory, run time and growth over repeated runs, and choose the collection limit from them. | ST12, S-2, NetLab-Model:M-18 | ready ([Time load series](https://github.com/networmix/NetLab-Model/blob/main/docs/design/time-load-series.md)) | implemented | [Direction load series](reference.md#direction-load-series), [load tests](../tests/adapters/test_time_load_series.py), [loss tests](../tests/adapters/test_time_loss_series.py). Raise Sim's minimum NetLab-Model version in the Sim release after the compatible Model release. |
| RV | Review IP forwarding, SRv6, agents and runtime state. Record the impact, reproducer and owner of each defect. | – | ready ([Review scope](design/stabilization.md#rv-review-of-the-implemented-product)) | implemented | [Forwarding and time boundaries](history/stabilization.md) records the verified rules. Five blocking defects were assigned to FX. The cost of repeated RIB size queries remains a scale question for F1a. |
| FX | Fixes of confirmed defects in the implemented product, with regressions and independent confirmation | RV | ready ([Fix criteria](design/stabilization.md#fx-confirmed-defect-fixes)) | implemented | [Resolver and NHT](../tests/test_fingerprints.py), [steering](../tests/model/test_policies.py), [aggregate datagrams](../tests/runtime/test_transport_integration.py) and [step limits](../tests/runtime/test_simulation.py) have fixes and regressions. [Time question regressions](../tests/adapters/test_model_frontend.py) cover wide ECMP groups, discarded self-pairs and replay. |
| S1a | `PMap` changed-key certificate | S0, Stabilization | [pending](design/protocols.md#s1a-and-s1b-certificates-and-packed-tables) | planned | |
| S1b | `PackedTable`, append-only first version, and its index gate | S0, Stabilization | [pending](design/protocols.md#s1a-and-s1b-certificates-and-packed-tables) | planned | |
| F0 | Additive contract records: commands, views, persistent state, RIB feed, `RowNotice`, NHT modes, transport options, settings root field with delta, labels, packed-table and programming record types, records F1 and F2 share | Stabilization | [pending](design/protocols.md#f0-contract-additions) | partly implemented | [Per-node client profiles](design/protocols.md#per-node-client-profiles) and [agent regression](../tests/runtime/test_agents.py). Agents run on [exact clocks](../tests/runtime/test_protocol_delays.py). |
| C6 | Zero-commit publication and off-tree runtime bookkeeping | F0 | [pending](design/protocols.md#c6-zero-commit-publication) | planned | Known gap: [an idle agent run still commits](design/protocols.md#current-behaviour) |
| F1a | Extend order-independent resolution and its per-leg cycle rule to protocol routes | F0 | [pending](design/protocols.md#f1a-order-independent-resolver) | partly implemented | [Path enumeration](../tests/model/test_recursive_resolution.py) and [extended fingerprints](../tests/test_fingerprints.py) cover existing inputs, including row outcomes, adjacencies, policy selection, NHT and pending installation. The row outcomes also cover groups with discard, receive and local SID actions. Extend the checks to protocol routes after F0. |
| F2a | Delivery of F0 records: commands, configuration, views, change keys | F0, C6 | [pending](design/protocols.md#pending-contracts) | planned | |
| F3 | Transport: scoped accept identity, TTL, GTSM, wildcard listeners | F0 | [pending](design/protocols.md#pending-contracts) | planned | |
| F4 | Domain-scoped oracle IGP, materialized | F0 | [pending](design/protocols.md#pending-contracts) | partly implemented | [Flow-scoped transit and local SPF timing](design/routing-domains.md) with [native witnesses](../tests/runtime/test_routing_domains.py). [Ports outside the IGP](../tests/runtime/test_protocol_delays.py) are available. Protocol underlay isolation and per-instance clients remain. |
| F5 | Protocol toolkit: SPF, timers on a shared persistent priority structure, route operations, sizes, references, test harness | Stabilization | [pending](design/protocols.md#f5-protocol-toolkit) | planned | |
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
| BG3 | Inbound, next hops and path tracking, the `frr` and `rfc4271` decision flavors, Loc-RIB on `PackedTable` with stable path slots, install; differential source fixtures | BG2, X, F4, RP1, S1b; performance exit F1c, F2c | [pending](design/protocols.md#pending-contracts) | partly implemented | [Decision tests](../tests/agents/test_bgp.py) cover the order through the IGP cost, multipath and next-hop tracking. [Time questions](../tests/adapters/test_open_r_questions.py) separate local repair from IGP route changes and BGP decisions. MED, ORIGIN, the `frr` flavor, policy and packed tables remain. |
| BG4 | Outbound, policy hooks, MRAI, gate profiles, origination | BG3; performance exit F1c, F2c | [pending](design/protocols.md#pending-contracts) | partly implemented | [Advertisement tests](../tests/agents/test_bgp.py) cover the best path, withdrawals and path lengthening for a drain. Policy hooks, MRAI, gate profiles and origination of other prefixes remain. |
| BG5 | Route reflection | BG4 | [pending](design/protocols.md#pending-contracts) | planned | |
| BG6 | Confederations | BG4 | [pending](design/protocols.md#pending-contracts) | planned | |
| BG7 | Conformance, FRR adapter and route-policy interfaces, differential lane | BG5, BG6 | [pending](design/protocols.md#pending-contracts) | planned | |
| IX | Integration scenarios | OR6, BG7, RP4, A1, F7b | [pending](design/protocols.md#pending-contracts) | partly implemented | [Open/R tests](../tests/agents/test_open_r.py). BGP over single-area Open/R. Other combinations remain. |

## Milestones

- **Stabilization** covers RV and FX. Further work on the protocol foundation
  waits for both items and confirmation of every blocking fix.
- **M0**: S0, F0, F5. Open: the remaining F0 records and F5.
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
- FX owns every confirmed defect of the implemented product (code, tests,
  documentation).
  An FX change that delivers part of F1a (such as the extended fingerprints or
  the resolver correction for current inputs) updates F1a's row to that
  subset, with its evidence; F1a keeps its F0 dependency and delivers only the
  remaining guarantees.

## Deferred

Not scheduled. One entry per item: what it is, and why it is not scheduled or what would make it worth doing.

- **Protection of tunnels in model time studies**: a head with `switchover: true`
  that moves traffic off a tunnel broken further along, and a backup path
  installed in advance at the point of failure (primary and backup). Start when
  a study compares them with the wait for the controller. The first has its
  field in NetLab-Model, the second needs one.
- **Maintenance beside tunnels** beyond Open/R soft drains: start when a
  study needs to guarantee that tunnels leave a link before work starts.
- **Several routing domains in model time studies**: a user wants regions or planes with their own
  timers, IGP and controller in one question. The adapter refuses more than one domain
  (`Domain-scoped routing is unavailable`, [`_adapter.py`](../netlab_sim/_adapter.py)), although the
  engine already scopes transit and SPF timing ([routing domains](design/routing-domains.md)). F4 is
  the rest of the engine work. Meshes in several domains also need NetLab-Model to accept them.
- **Route reflectors in model time studies**: a user wants to see how reflection hides paths and delays
  convergence in a large AS. Sim models no reflection ([BGP](reference.md#bgp)) and NetLab-Model derives
  a full iBGP mesh. Start after BG5, with a field in NetLab-Model for reflectors and their clients.
- **Cost of Open/R agents**: a user wants time questions with Open/R on networks of hundreds of routers.
  One link cut in a ring with chords (100 routers, 200 links, 3 s horizon) takes 9.7 s with `open_r` and
  1.0 s with `shortest_paths`; 48 routers take 2.6 s and 0.26 s (Apple silicon, Python 3.13, one run each).
  At 48 routers over half of the profiled time is `validate_immutable`
  ([`_model/state.py`](../netlab_sim/_model/state.py)), which runs on every commit, and most of the run is
  the warm-up before the cut. Start there and with C6 before changing the protocol agent.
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
  engine, the network model with SRv6, protocol agents and native failure
  studies. The engine and native studies are internal. The public
  interface answers model time questions. Start when users need protocol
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
  SRv6 services, an analytical BGP solver, optimal route reflection
  ([source](design/archive/protocols-r8.md#validation-and-scope)).
- **Open/R**: KSP2 and UCMP, the RIB policy API, an RTT step detector model.
- **Common**: a control-plane CPU model, incremental SPF, native kernels.
- **Network layer**: resilient hashing, nested B6, REPLACE-C-SID, multi-client
  BSIDs, midpoint protection, VRFs, runtime checkpoint, in-band transport,
  `loop_model=AMPLIFY`
  ([source](design/archive/network-layer-r17.md)).
- **Publishing trigger instructions**: document package publication from a published GitHub release and the manual Test
  PyPI path, matching `.github/workflows/publish.yml`; add this when release instructions are prepared so maintainers
  can distinguish a version tag from publication.
