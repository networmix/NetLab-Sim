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

The rows were assessed at commit `4514276` (31 October 2026); items that landed before this roadmap keep
their known landing commits as history.

The protocol design's authoritative slice table, with its later amendments of
edges, applied, preceded by the stabilization slices RV and FX. `MS`
in the Needs column is the whole [MS milestone](#milestones). `X` is the
integration boundary F1b + F2b + F8, which lands as one change.

| ID | Work | Needs | Contract | Implementation | Evidence |
|---|---|---|---|---|---|
| Gate A | Plain-IP simulator: state tree, interfaces, static and oracle routing, recursive FIB resolver, placement, studies, Core adapter; scale fixes T1–T7 | – | — | implemented | Internal since the public interface became model time questions; the Core adapter was removed. Landed `c2d658e`…`01591de`; reports [T1](history/t1-pmap-sharding.md), [T2](history/t2-scoped-batches.md), [T2B](history/t2b-convergence-boundaries.md), [T2C](history/t2c-committed-root-derivations.md), [T3](history/t3-rib-indexes.md), [T3B](history/t3b-rib-updates.md), [T4](history/t4-deadline-heap.md), [T6](history/t6-failure-studies.md), [T7](history/t7-scoped-l3.md) |
| Gate B | SRv6: SIDs and micro-SIDs, SR policies and steering, NEXT-C-SID, packet chains, SONiC subset | – | — | implemented | Internal since the public interface became model time questions; the SONiC adapter was removed. Landed `ecd32d6`…`02c9fbb`; no history report |
| Gate C | Agent contract, NHT, transport and sessions, reference link-state agent, study windows | – | — | implemented | Internal since the public interface became model time questions. Landed `9032ea8`…`380691a`; reports [C2](history/c2-nht.md), [C2F](history/c2f-nht-runtime-seams.md), [C2R](history/c2r-nht-detached-queries.md), [C4](history/c4-reference-agent.md), [C5](history/c5-study-windows.md) |
| S0 | Scale hygiene: locator index, SRv6 consumer index without copy, arithmetic masks, bounded retention defaults, compact PRNG | – | — | implemented | Landed `27e92cd`…`b10be0e`, seed lifecycle fix `9d53746`; reports [W1](history/s0-w1-locator-index.md), [W2](history/s0-w2-masks-retention.md), [W3](history/s0-w3-prng.md) |
| ST1 | Install ready routing tables by device, keeping the original FIB deadline | – | [Model time questions](reference.md#model-time-questions) | implemented | [Timer tests](../tests/runtime/test_timers.py). Report [Routing timers](history/st-t-timers.md). |
| ST2 | Coalesce learned changes into a pending SPF run, with a native per-device delay | ST1 | [Model time questions](reference.md#model-time-questions) | implemented | [Timer tests](../tests/runtime/test_timers.py) and [report](history/st-t-timers.md). Domain assignments use the same per-device clock, with conflict handling covered by [routing domain tests](../tests/runtime/test_routing_domains.py). |
| ST14 | Learn failed nodes through the separate reports of their incident links | ST2 | [Model time questions](reference.md#model-time-questions) | implemented | [Timer tests](../tests/runtime/test_timers.py). Report [Routing timers](history/st-t-timers.md). |
| ST3 | Prune installed next-hop members at local detection | ST14 | [Model time questions](reference.md#model-time-questions) | implemented | [Timer tests](../tests/runtime/test_timers.py) and [packet loss tests](../tests/runtime/test_packet_loss.py). Report [Routing timers](history/st-t-timers.md). |
| ST9 | Apply explicit fault schedules to resolved circuits | – | [Model time questions](reference.md#model-time-questions) | implemented | [Timed-effects tests](../tests/runtime/test_event_lane.py) |
| ST6 | Drop data with routing up and optionally mitigate | ST5 | [Timed effects](design/timed-effects.md) | implemented | [Timed-effects tests](../tests/runtime/test_event_lane.py) |
| ST5 | Withdraw, raise metrics or mark elements last resort over timed intervals | – | [Maintenance and gates](reference.md#maintenance-and-gates) | implemented | [Timed-effects tests](../tests/runtime/test_event_lane.py) |
| ST8 | Execute maintenance windows and limits with a caller-provided gate | ST5 | [Maintenance and gates](reference.md#maintenance-and-gates) | implemented | [Timed-effects tests](../tests/runtime/test_event_lane.py) |
| ST13 | Report study coverage and reduce peaks over covered time | – | [Model time questions](reference.md#model-time-questions) | implemented | [Study windows](../tests/runtime/test_study_windows.py) and [timed-effects tests](../tests/runtime/test_event_lane.py) |
| ST11 | Charge payload against directional capacity and report wire rates separately | – | [Traffic accounting](reference.md#traffic-accounting) | implemented | [Traffic basis tests](../tests/model/test_traffic_basis.py) and [report](history/st-f-traffic-accounting.md). |
| ST4 | Account for individual fluid loop shares and refuse replay of a looped table capture | ST11 | [Traffic accounting](reference.md#traffic-accounting) | implemented | [Loop witnesses](../tests/runtime/test_flow_lane.py) and [report](history/st-f-traffic-accounting.md). |
| ST10 | Apply whole-unit priority sharing and endpoint excusals to the installed forwarding between events | ST11, ST4 | [Traffic accounting](reference.md#traffic-accounting) | implemented | [Placement and loss witnesses](../tests/runtime/test_flow_lane.py) and [report](history/st-f-traffic-accounting.md). |
| S-1 | Adapt bound model time requests, identities, units and timers to native simulation | ST10 | [Model time questions](reference.md#model-time-questions) | implemented | [Model adapter tests](../tests/adapters/test_model_frontend.py), including the installed lane |
| ST12 | Return typed covered time studies and optional installed forwarding captures through the model result boundary | S-1, ST13 | [Model time questions](reference.md#model-time-questions) | implemented | [50-ms diamond](../tests/adapters/test_model_frontend.py) through a written model in seconds and milliseconds |
| SM-1 | Export a replayable forwarding capture with model identities and source offers | ST12 | [Model time questions](reference.md#model-time-questions) | implemented | [Recorded replay tests](../tests/adapters/test_model_frontend.py), including a spawned process |
| S-2 | Carry coverage and stop statuses through attached time results | ST12, SM-1 | [Model time questions](reference.md#model-time-questions) | implemented | [Model adapter tests](../tests/adapters/test_model_frontend.py) |
| SM-2 | Execute bound maintenance with static requirements checked by a caller-provided gate | S-1, ST8 | [Maintenance and gates](reference.md#maintenance-and-gates) | implemented | [Model adapter tests](../tests/adapters/test_model_frontend.py) |
| S-3 | Write attached time results in NetLab-Model's shared `netlab-answers/2` schema | S-2 | [Standalone command](reference.md#standalone-command) | implemented | [CLI round trips and publication tests](../tests/adapters/test_model_cli.py) |
| S-4 | Make NetLab-Model the only document input for time studies and keep native Python studies independent | S-1, S-3 | [not needed](reference.md#model-time-questions) | implemented | [Model-path report](history/s-4-model-entry.md) |
| RV | Review of Gate A, Gate B, Gate C and S0: graded findings with reproducers and owners | – | [pending](design/stabilization.md#rv-review-of-the-implemented-product) | planned | |
| FX | Fixes of confirmed defects in the implemented product, including today's resolver cycle, depth and order defects, with regressions and independent confirmation | RV | [pending](design/stabilization.md#fx-confirmed-defect-fixes) | planned | |
| S1a | `PMap` changed-key certificate | S0, MS | [pending](design/protocols.md#s1a-and-s1b-certificates-and-packed-tables) | planned | |
| S1b | `PackedTable`, append-only first version, and its index gate | S0, MS | [pending](design/protocols.md#s1a-and-s1b-certificates-and-packed-tables) | planned | |
| F0 | Additive contract records: commands, views, persistent state, RIB feed, `RowNotice`, NHT modes, transport options, settings root field with delta, labels, packed-table and programming record types, records F1 and F2 share | MS | [pending](design/protocols.md#f0-contract-additions) | planned | Known gap: [client profiles are network-wide](design/protocols.md#per-node-client-profiles) |
| C6 | Zero-commit publication and off-tree runtime bookkeeping | F0 | [pending](design/protocols.md#c6-zero-commit-publication) | planned | Known gap: [an idle agent run still commits](design/protocols.md#current-behaviour) |
| F1a | Order-independent resolver with the per-leg cycle rule; extended fingerprints | F0 | [pending](design/protocols.md#f1a-order-independent-resolver) | planned | Known defect: [answers depend on unrelated routes and order](design/protocols.md#two-separating-examples); FX owns its correction for current inputs |
| F2a | Delivery of F0 records: commands, configuration, views, change keys | F0, C6 | [pending](design/protocols.md#pending-contracts) | planned | |
| F3 | Transport: scoped accept identity, TTL, GTSM, wildcard listeners | F0 | [pending](design/protocols.md#pending-contracts) | planned | |
| F4 | Domain-scoped oracle IGP, materialized | F0 | [pending](design/protocols.md#pending-contracts) | partly implemented | [Flow-scoped transit and local SPF timing](design/routing-domains.md) with [native witnesses](../tests/runtime/test_routing_domains.py). Protocol underlay isolation and per-instance clients remain. |
| F5 | Protocol toolkit: SPF, timers on a shared persistent priority structure, route operations, sizes, references, test harness | MS | [pending](design/protocols.md#f5-protocol-toolkit) | planned | |
| F7a | Settings: schema, dialects and profiles as data, device layer, transaction and action plan, root delta, minimal provenance | F0 | [pending](design/protocols.md#pending-contracts) | planned | |
| RP1 | Route-policy language and evaluator | F0, F7a | [pending](design/routing-policy.md) | planned | |
| X | F1b + F2b + F8: persistent packed FIB with group versions; RIB submission boundary; RIB feed and owner notifications; NHT installed mode; programming contract with ERROR completion and sync completion | S1a, S1b, F1a, F2a | [pending](design/protocols.md#pending-contracts) | planned | |
| F1c | Incremental resolution with the full resolver as oracle | X, design gate | [pending](design/protocols.md#pending-contracts) | planned | |
| F2c | Runtime scale: lazy context, per-client identity notifications, admission via S1a | F2a, S1a; performance exit after X | [pending](design/protocols.md#pending-contracts) | planned | |
| RP3 | RIB admission with retained submissions; candidate-next-hop activation filter per original next hop; `nht` resolution scope | X, RP1 | [pending](design/routing-policy.md) | planned | |
| RP4 | Forwarding-scope resolution filter; `FIB_INSTALL` exclusion | F1c, X, RP1 | [pending](design/routing-policy.md) | planned | |
| A1 | Lazy analytical forwarding query | F4, X | [pending](design/protocols.md#pending-contracts) | planned | |
| F7b | Group selectors, presets, `explain`, generated settings docs | F7a | [pending](design/protocols.md#pending-contracts) | planned | |
| OR1 | Open/R Spark and the agent shell | F0, F2a, F5, F7a | [pending](design/protocols.md#pending-contracts) | planned | |
| OR2 | LinkMonitor and KvStore | OR1 | [pending](design/protocols.md#pending-contracts) | planned | |
| OR3 | Decision, PrefixManager, Fib with sync completion | OR2, X | [pending](design/protocols.md#pending-contracts) | planned | |
| OR4 | Multi-area | OR3 | [pending](design/protocols.md#pending-contracts) | planned | |
| OR5 | Drain, overload, RIB-feed injection | OR4, RP1 | [pending](design/protocols.md#pending-contracts) | planned | |
| OR6 | Passport, study integration, learned SR | OR4, OR5; performance exit F1c, F2c | [pending](design/protocols.md#pending-contracts) | planned | |
| BG1 | BGP types, AS_PATH, peers, settings fragment | F5, F7a | [pending](design/protocols.md#pending-contracts) | planned | |
| BG2 | Sessions and FSM; a session-only NHT registration in `rib` mode for connect gating until the installed mode lands in X | BG1, F2a, F3 | [pending](design/protocols.md#pending-contracts) | planned | |
| BG3 | Inbound, next hops and path tracking, the `frr` and `rfc4271` decision flavors, Loc-RIB on `PackedTable` with stable path slots, install; differential source fixtures | BG2, X, F4, RP1, S1b; performance exit F1c, F2c | [pending](design/protocols.md#pending-contracts) | planned | |
| BG4 | Outbound, policy hooks, MRAI, gate profiles, origination | BG3; performance exit F1c, F2c | [pending](design/protocols.md#pending-contracts) | planned | |
| BG5 | Route reflection | BG4 | [pending](design/protocols.md#pending-contracts) | planned | |
| BG6 | Confederations | BG4 | [pending](design/protocols.md#pending-contracts) | planned | |
| BG7 | Conformance, FRR adapter and route-policy interfaces, differential lane | BG5, BG6 | [pending](design/protocols.md#pending-contracts) | planned | |
| IX | Integration scenarios | OR6, BG7, RP4, A1, F7b | [pending](design/protocols.md#pending-contracts) | planned | |

## Milestones

- **MS**: RV, FX. FX starts from RV's findings. MS closes when both are
  done and every blocker they found is fixed and confirmed. The remaining M0
  work, and every new foundation slice, waits for MS.
- **M0**: S0, F0, F5. Open: F0 and F5 are planned.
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
  F2c consumes S1 and X.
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

- **SRv6 in model time studies**: start when a study needs locators, SIDs,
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
  studies. The engine and native studies are internal. The two bridges, to
  SONiC configuration and to NetGraph-Core graphs, were removed. The public
  interface answers model time questions. Start when users need protocol
  experiments that the model language cannot state; it needs its own
  documented, stable interface.
- **F6**, downstream invalidation narrowed by FIB diffs: optional, only if
  integration profiles show the conservative scans dominating
  ([source](design/archive/protocols-r8.md#f6-downstream-invalidation-measured-optional)).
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
  ([source](design/archive/protocols-r8.md#10-deferred-named-extension-points)).
- **Open/R**: KSP2 and UCMP, the RIB policy API, an RTT step detector model.
- **Common**: a control-plane CPU model, incremental SPF, native kernels.
- **Network layer**: resilient hashing, nested B6, REPLACE-C-SID, multi-client
  BSIDs, midpoint protection, VRFs, runtime checkpoint, in-band transport,
  `loop_model=AMPLIFY`
  ([source](design/archive/network-layer-r17.md#gates-and-phases)).
- **Publishing trigger instructions**: document package publication from a published GitHub release and the manual Test
  PyPI path, matching `.github/workflows/publish.yml`; add this when release instructions are prepared so maintainers
  can distinguish a version tag from publication.
