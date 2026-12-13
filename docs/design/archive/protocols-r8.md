# Protocol design sources

The [protocol proposal](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md)
specifies the planned Open/R and BGP agents. The [foundation contract](../protocols.md)
defines the shared services. See [pending contracts](../protocols.md#pending-contracts)
for requirements that still need to be reconciled. Within the proposal,
section 16 takes precedence over section 15, which takes precedence over
the earlier sections.

## Settings and precedence

- [2A. Settings: per-node overrides, dialects and presets](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#2a-settings-per-node-overrides-dialects-and-presets)
- [2A.3 Layers and precedence](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#2a3-layers-and-precedence)
- [2B. FRR versions: 10.5 versus modern, and what becomes a setting](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#2b-frr-versions-105-versus-modern-and-what-becomes-a-setting)

## Shared protocol services

- [F1. Resolver: deterministic semantics, persistent FIB, then incremental](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#f1-resolver-deterministic-semantics-persistent-fib-then-incremental)
- [F2. Agent runtime at scale](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#f2-agent-runtime-at-scale)
- [F3. Transport for BGP](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#f3-transport-for-bgp)
- [F4. Domain-scoped oracle IGP](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#f4-domain-scoped-oracle-igp)
- [F6. Downstream invalidation (measured, optional)](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#f6-downstream-invalidation-measured-optional)
- [Forwarding programming contract](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#f8-forwarding-programming-contract-d14-section-513)

## Protocols and integration

- [4. Open/R](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#4-openr)
- [5. BGP](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#5-bgp)
- [5.13 FIB programming, acknowledgement gating and advertising inactive routes](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#513-fib-programming-acknowledgement-gating-and-advertising-inactive-routes)
- [6. Integration scenarios (IX)](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#6-integration-scenarios-ix)
- [16.7 RFC 8212](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#167-rfc-8212-finding-15)

## Implementation requirements

- [12.3 Foundation slices](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#123-foundation-slices)
- [12.4 Open/R slices](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#124-openr-slices)
- [12.5 BGP slices](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#125-bgp-slices)
- [15.3 runtime and state semantics](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#153-p1s-on-runtime-and-state-semantics)
- [15.5 settings and configuration](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#155-p1s-on-settings-and-configuration)
- [15.6 programming, sync and sessions](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#156-p1s-on-programming-sync-and-sessions)
- [BGP behaviour](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#157-bgp-corrections-findings-18-19-20)
- [Scope and dependencies](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#158-streamlining-revised-findings-21-22)
- [Analytical forwarding queries](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#168-body-cleanup-and-a1-finding-16)

## Validation and scope

- [7. Verification](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#7-verification)
- [9. Risks and open questions](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#9-risks-and-open-questions)
- [10. Deferred (named extension points)](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md#10-deferred-named-extension-points)
