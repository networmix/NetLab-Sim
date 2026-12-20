# Routing domains and shortest paths

This page describes the internal routing oracle. The [model interface](../reference.md#model-time-questions)
accepts at most one routing domain.

The oracle reads one learned physical topology per address family. For each
flow, the set of barred routers is derived from its endpoints and routing
domain membership, using the transit rule: a router is eligible for a flow
if it belongs to no routing domain, or if any of its domains permits transit
or holds one of the flow's ends.
The oracle removes those routers' adjacencies and prefix advertisements
before computing shortest paths. It does not confine the computation to
routers in the source's domain.

The physical topology and the timer pipeline are shared. The oracle enumerates
distinct eligibility masks from configured source memberships and destination
host ownership, not from offered traffic. Each distinct nonempty set of barred
routers gets its own oracle rows and resolved table before any flow needs it.
Equivalent source memberships and destination ownership are grouped before
forming pairs, so repeating an endpoint with the same eligibility adds no table.
The empty mask uses the ordinary table. Different sources with the same
destination can therefore choose different next hops at the same transit
router. Both the fluid walk and the packet-by-packet hash walk carry the
original endpoints through every hop. Each router selects the context using
its own installed endpoint selector. The ready selector comes from the same
topology as its ready oracle rows, and FIB installation publishes it with
those tables even when their rows did not change. Placement still accounts
for every direction on one common capacity ledger.

A report is learned immediately throughout the network. Every affected
router runs all of its computations at its own SPF deadline. It resolves
and installs all ready contexts in the same FIB stage as its ordinary table.
Adding, removing or changing a demand only changes placement. It neither
starts SPF nor advances forwarding generations.
Placement observes only installed contexts. It may read different table
generations at different routers. A capture checks each scoped table for
cycles and, when installed address ownership differs, checks the paths formed
by routers selecting different contexts for the same endpoints.

The [native witnesses](../../tests/runtime/test_routing_domains.py) check
directional loads, concurrent flows with different eligibility, a lost
eligible path, first-report detection and local SPF timing, and replacement
of a ready table without postponing its FIB deadline. They also check that
unrelated traffic leaves a failure deadline unchanged, that a new offer uses
the existing table immediately, and that capture detects scoped cycles at zero
offer. An address acquiring a second owner leaves the old 4 Gb/s path in use
until the forwarding router installs at 1.375 s. The next interval carries
10 Gb/s, whether the new selection is a new or previously installed table.
