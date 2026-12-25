# Design

The [routing domains](routing-domains.md) and [timed effects](timed-effects.md)
pages describe the simulator as it works now. The protocol and route-policy
pages specify the target for Open/R, BGP and route policy; the
[roadmap](../roadmap.md) says which part of it is implemented. The
[reference](../reference.md) describes what model time questions can use.

## Which document decides what

| Question | Where the answer lives |
|---|---|
| What the code does now | The [README](../../README.md), the [reference](../reference.md), and the tests. |
| What future work must guarantee | The design pages below. Each statement is a requirement for planned code, or an internal guarantee or decision that implemented code still keeps; neither is user documentation |
| What is planned, in which order, and its state | The [roadmap](../roadmap.md), the only place with status |
| Where a requirement came from | The proposals, at a fixed commit: [protocols](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md), [route policy](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/routing-policy-r4.md) and its [validation](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/routing-policy-reviews.md), [network layer](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/network-layer-r17.md). Their names, code sketches and measurements do not describe the release. The current design takes precedence. |

When a design page and the code disagree, the code describes today and the page
describes the target; the roadmap row says which slice closes the gap. When
a proposal and a design page disagree, the design page wins.

## Pages

- [Protocol foundation](protocols.md): the common design decisions, the
  contracts for F0 and F5, the requirements for F1a, C6, S1a and S1b, and the
  list of pending contracts with their sources.
- [Routing policy](routing-policy.md): the route-policy language, attachment
  points, per-node configuration, lifecycle and the acceptance examples E01 to
  E24.
- [Routing domains](routing-domains.md): flow eligibility, scoped oracle
  routes and installation on each router's timer.
- [Timed effects](timed-effects.md): where timed causes, drain effects, gate
  decisions and covered-interval reductions live.

## Pending contracts

The roadmap records whether a slice's contract is ready
([status values](../roadmap.md#status-values)). Reconciling a pending contract
means: collect every requirement from the source sections and from all later
amendments of them, write them as exact rules with the examples and tests that
check them, and resolve or record each conflict. A pending contract is
reconciled before its implementation starts, not all at once: work on the next
slice needs only its own contract and those it depends on.

Rules for these pages:

- Each requirement is stated in one place. The roadmap holds order and state, a
  design page holds the rule, and neither repeats the other.
- A design page names no status and no schedule. Planned names (records,
  modules, settings) are written as code-formatted names and are not links;
  links to code point only at files that exist.
- A behaviour taken from another implementation (FRR, Open/R) names its pinned
  source. Such a statement is a vendor reference until a reproducer or pinned
  fixture confirms it.
- When a slice lands, the behaviour users rely on moves into the README or the
  reference in the same change. Internal guarantees, their proofs and
  decisions that still bind later work may stay on the design page; anything
  that is no longer true or no longer binding is removed.

How the roadmap is kept current is under
[Maintaining the roadmap](../roadmap.md#maintaining-the-roadmap).
