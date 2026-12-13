# Stabilization

This page states what the stabilization work must guarantee: a review of the
implemented product (RV) and the fixes for confirmed defects (FX). Order,
ownership and state are in [docs/roadmap.md](../roadmap.md).

## What counts as a defect

- A defect is a wrong result, a crash or a wrong error in a scenario the
  product supports today: the README, the reference, the tests or the domain's
  first principles give a different answer. It is shown by the source and a
  reproducer on a pinned commit.
- Behaviour that a planned slice adds is not a defect unless a current
  contract is shown to be violated. Two examples: an idle agent run still
  commits ([C6](protocols.md#current-behaviour)), and client profiles are
  network-wide ([F0](protocols.md#per-node-client-profiles)).

## RV: review of the implemented product

- Review IP forwarding, SRv6, agents and runtime state at a pinned commit.
  The review assesses
  implemented behaviour, architecture and code, tests and documentation, the
  supported integrations, and scale risks in proportion. Expected answers are
  derived independently of the code. A passing suite does not show the
  absence of defects, and tests skipped for a missing optional package count
  as not run.
- Every finding has a reproducer, a grade (blocks an existing supported
  scenario, does not block, or is not a defect) and an owning slice.
- The [static route examples](protocols.md#two-separating-examples) must
  give the same answer in either prefix order.
- Record the verified rules and reproducing examples in the implementation notes.

## FX: confirmed defect fixes

- FX fixes and confirms the blockers found by RV that the
  [roadmap](../roadmap.md#landing-rules) assigns to it. Each fix has a regression
  test that fails on the old code and an independent confirmation of the fix
  and of its intended differences.
- A deferred finding that does not block names its owning slice and the
  reason. A finding is not closed by being graded.
- **Resolver.** The [static route tests](../../tests/model/test_routing.py)
  cover the cycle with a direct exit and the chain at the depth limit.
  Further changes must preserve these cases and cover the remaining F1a
  rules for existing static routes, links and next-hop types.
  Before those changes, FX meets F1a's fingerprint rule
  ([future requirements](protocols.md#future-requirements)) for current inputs. It extends
  `tests/test_fingerprints.py` to the outputs and scenarios listed there,
  records the baselines, and lists and confirms every difference as intended.
  The correction changes the one resolver in place, with no fallback or
  second resolver.
- FX is complete when every blocker assigned to it is fixed and confirmed and
  every other finding has an owner and a reason.
