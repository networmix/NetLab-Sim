# Routing domains and shortest paths

This page describes how the built-in shortest-path routing (the oracle) treats
routing domains. The [model interface](../reference.md#model-time-questions)
accepts at most one routing domain; the mechanism below supports several.

## Which routers a flow may use

A router is eligible for a flow if it belongs to no routing domain, or if any of
its domains permits transit or contains one of the ends of the flow. For each
flow the oracle removes the adjacencies and prefix advertisements of the other
routers, the barred ones, before it calculates shortest paths. It does not
confine the calculation to the domain of the source. All flows share one learned
topology per address family.

Two sources with the same destination can therefore choose different next hops
at the same transit router. Both the fluid walk and the packet-by-packet walk
carry the original endpoints through every hop, and each router uses them to
select one of its installed tables.

## Tables

Each distinct nonempty set of barred routers has its own oracle rows and its own
resolved table, called a context here. Flows that bar no router use the ordinary
table. The sets follow from the configured domain memberships of the sources and
from the ownership of the destination addresses, not from the offered traffic,
so every table exists before a flow needs it. Endpoints with the same
eligibility are grouped first, and repeating such an endpoint adds no table.

The selector that maps endpoints to contexts is calculated from the same
topology as the rows. It is installed together with the tables, even when their
rows did not change.

## Timing

A failure report is learned immediately throughout the network. Every affected
router runs all its calculations when its own SPF delay ends, and installs all
contexts in the same step as its ordinary table. Adding, removing or changing a
demand changes only the placement: it neither starts SPF nor installs a table.

Placement reads the installed contexts, which can come from different
calculations at different routers, and accounts for every direction in one
common capacity ledger. A capture of the tables checks each context for cycles.
When the installed address ownership differs between routers, it also checks the
paths that arise from routers selecting different contexts for the same
endpoints.

## Tests

The [routing-domain tests](../../tests/runtime/test_routing_domains.py) check
loads by direction, concurrent flows with different eligibility, the loss of an
eligible path, detection by the first report, local SPF timing, and the
replacement of a ready table without a later installation. They also check that
unrelated traffic does not move the time of an installation, that a new offer
uses the existing table at once, and that a capture finds cycles in a context
without traffic.

One of the cases gives an address a second owner. The old path, which carries
4 Gb/s, stays in use until the forwarding router installs the new selection at
1.375 s, and the next interval carries 10 Gb/s, whether the selected table is new
or was already installed.
