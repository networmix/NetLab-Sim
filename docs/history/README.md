# Implementation notes

These notes connect simulator behaviour to the tests that check it. For the
public API, see the [README](../../README.md) and [reference](../reference.md).
The native simulator is internal. Benchmark drivers and raw measurements
are in [benchmarks](../../benchmarks).

## Model questions

- [Package and command names](rename-project-identity.md)
- [Model documents and native studies](s-4-model-entry.md)
- [Model time adapter and recorded forwarding](st12-model-time-questions.md)
- [Time coverage and maintenance admission](s-2-time-coverage-and-gates.md)
- [Common answers documents](s-3-common-answers.md)

## Routing and failures

- [Forwarding and time boundaries](stabilization.md)
- [Routing timers](st-t-timers.md)
- [Routing domains and transit](st7-routing-domains.md)
- [Timed faults, drains and maintenance](st-e-timed-effects.md)
- [Traffic accounting](st-f-traffic-accounting.md)
- [Failure sources and serial studies](t6-failure-studies.md)
- [Native study windows](c5-study-windows.md)

## Protocol agents

- [Next-hop tracking and installed forwarding](c2-nht.md)
- [Detached queries and interface identity](c2r-nht-detached-queries.md)
- [Agent queries and SR policy invalidation](c2f-nht-runtime-seams.md)
- [Reference link-state protocol](c4-reference-agent.md)
- [Agent random streams](s0-w3-prng.md)

## Network state and scheduling

- [Persistent map sharding](t1-pmap-sharding.md)
- [Batching network changes](t2-scoped-batches.md)
- [Routing table snapshots in a batch](t2b-convergence-boundaries.md)
- [Derivations and observer dispatch](t2c-committed-root-derivations.md)
- [Routing table indexes](t3-rib-indexes.md)
- [Route ownership and incremental updates](t3b-rib-updates.md)
- [Scheduling deadlines](t4-deadline-heap.md)
- [Interface-scoped layer 3 derivation](t7-scoped-l3.md)
- [Locator validation and SRv6 consumers](s0-w1-locator-index.md)
- [Prefix lookup and timeline retention](s0-w2-masks-retention.md)
