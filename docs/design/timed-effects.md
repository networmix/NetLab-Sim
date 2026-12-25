# Timed effects

This page describes how the runtime combines failures, drains, health policies
and maintenance on one clock. The rules a user can rely on are in
[Maintenance and gates](../reference.md#maintenance-and-gates).

## Causes and effects

The runtime owns the clock and the lifetime of each effect, and effects are
independent of one another. A physical cause can name a group of wires without
becoming an element of the network: the run remembers the cause while the
network goes on using the circuits that survive. A drop is an effect on the data
plane only. It changes neither the administrative state of an element nor its
carrier.

Health policies and maintenance act on the same drain state but have separate
lifetimes. A hard drain filters the installed next hops on the sending side at
once. The next SPF run sees the excluded or more expensive element and publishes
new tables, which take effect after their own delay. Under a last-resort drain
each router first looks for a path that avoids the marked elements and uses an
ordinary search only if there is none, so routers can choose different
continuations.

## Health and the queue

For model questions, the resolver of NetLab-Model supplies the bounds that are
broken, the effective case and the occupancy of each domain. Sim observes how
long a violation lasts, after all repairs and failures of an instant have been
applied, and keeps the current drain for the `hold` of the policy after recovery.
The queue orders work and withdrawals by readiness and rank. If neither settles
which of several competing actions goes first, the run stops before that
instant.

## Projections

To answer a gate, admission projects the same calendar on a copy of the running
phases and health clocks. The copy starts no other work and introduces no
failures except the outages that have been announced. An active cause without an
announced repair lasts to the horizon, except that an installation in the
projection can end a failure that depends on the installed value. Static
questions are asked on the distinct projected cases. A failure that occurs later
can send a task back to the queue at its first planned shutdown.

## Observation

Loss, downtime and peak are accumulated over half-open intervals, so no history
of events is kept for them. Events at the same instant do not open an interval
between them. The network is settled before time zero, outside the observation,
and that preparation may process events at its own endpoint.
