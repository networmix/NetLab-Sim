# Forwarding and time boundaries

## Static lookup

Count the starting prefix and the final prefix with a direct exit against
the depth limit. Skip a prefix already on the current path. A separate
lookup from that prefix has its own budget and visited set.

- Give A a direct exit and a recursive hop to B. Give B a hop to A.
  A retains its exit and B reaches it through A. Both install in either
  prefix order.
- Point X1 through X9 at their successors and give X10 a direct exit.
  At depth eight, X3 through X10 install. X1 and X2 stay unresolved even
  when X10 is visited first.
- Give a direct exit weight 2 and a recursive hop weight 3. Split the
  latter equally between the same exit and another exit. The two totals
  are 3.5 and 1.5, so the installed weights are 7 and 3.

A recursive lookup through a connected prefix resolves the queried IP
address on that link. Through an explicit interface-only route it keeps
the interface and peer MAC, including on an unnumbered link. Next-hop
tracking uses the same rule for IPv4 and IPv6.

In a partial forwarding group, a row contributes when at least one of
its next hops resolves. A row with no exit reports `UNRESOLVED`. For
example, give one row a hop via an unreachable address and an equally
ranked row a direct exit on eth3. Only the eth3 row contributes. If the
first row also has a usable hop, both rows contribute. With
`all_or_nothing` a failure in either row rejects the group, so a
lower-ranked route can be selected.

The [routing](../../tests/model/test_routing.py),
[path enumeration](../../tests/model/test_recursive_resolution.py) and
[fingerprint](../../tests/test_fingerprints.py) tests exercise independent
roots, depth and ordering. The next-hop tracking tests distinguish a prospective
route from installed forwarding. For example, start with Po1 and eth3.
With a programming delay of 0.5 s, select eth3 at 1 s and Po1 at 1.25 s.
Tracking follows each selection. Installed forwarding retains both exits
and reports PENDING until the first deadline at 1.5 s, then uses Po1 alone.

## Time questions

With unit resolution, 65 equal parallel links of capacity one can carry
65 units. A discarded demand from a node to itself consumes no share.
The model frontend tests cover wide groups and discarded pairs.

For a weighted example, number 67 links from zero. Give even links weight
1, odd links weight 3 and every link capacity 5. Offer 134 units. With
whole-unit allocation and link order breaking ties, links 1 through 4
carry 9 units together. Cut them at 1 s and restore them at 6 s. Detection
takes 1 s, shortest-path computation 1 s and programming 2 s. The old
split loses 9 units per second until 5 s, or 36 in total. Local repair at
detection reduces the loss to 9. The full group returns at 9 s.

For maintenance, use three disjoint paths through B, C and E. Require
enough capacity after any one further cut. If one path suffices, at most
one distinct path can already be unavailable when admitting work. Drain B
at 0 s for 2.5 s. Cut the C path from 1 to 2.5 s and the E path from 2.5
to 4 s. At 2.5 s, draining E adds no unavailable path. Draining C would
add one. Start E then and C at 5 s.

## Segment routing and agents

For a list of N segments, the outer destination is the first segment.
A full routing header stores N addresses in reverse order. A reduced
header omits the first, and a single reduced segment needs no routing
header. The eight-bit extension length permits 127 stored addresses.
With a 32-bit block, six 16-bit identifiers fit per container. A 32-bit
identifier cannot straddle a boundary with only 16 bits left.

An agent reset invalidates its old timers. Arm a timer for 0.25 s after
startup and reset at 0.375 s. The new timer fires at 0.625 s. Rearming
another timer there for 0.5 s produces one expiration at 1.125 s.

Ingress steering matches a source port only when the packet carries
a transport header with that port. UDP port zero is a valid match.
Agent datagrams require a usable outgoing family on Ethernet and
aggregates both when sent and when delivered. Explicit link-local
datagrams can use either family.

`settle` processes events at the current time. `run_derivations` processes
deferred work at the head of the event queue. Either returns the number
of steps when its eligible work is finished, even at the exact step
limit.
