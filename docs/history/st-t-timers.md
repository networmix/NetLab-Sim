# Routing timers

Physical loss, carrier detection, route computation and FIB installation are
separate simulation events. The oracle learns the links of a failed device
one by one. Each device computes at its first pending SPF deadline and
installs the newest ready table at its first pending FIB deadline.
[Local repair](../reference.md#model-time-questions) skips failed next hops
at local detection only if a usable member remains after hard drains.

A router that recovers before any neighbour reports the outage keeps its
tables. A reported outage clears them, and the router rebuilds them after
its return. A surviving bundle does not trigger SPF when it loses one
member. With unequal hold-downs, an unnumbered link returns to the learned
topology only when both sides are up.

The [timer tests](../../tests/runtime/test_timers.py) exercise a diamond with
0.05 s detection and 0.20 s programming. An SPF delay of 0 or 0.05 s moves the
installation from 0.25 to 0.30 s after the cut, with loss of 1.25 or 1.5 Gb.
Local repair limits the loss in that diamond to 0.25 Gb. A short cut changes
no FIB entries. Two cuts within one FIB installation window still install at the first
deadline and lose 0.6 Gb.

The native oracle shares its topology and per-device timers across
[routing domains](st7-routing-domains.md).
