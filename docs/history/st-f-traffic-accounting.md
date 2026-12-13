# Traffic accounting

Capacity, utilization and directed placement loads count payload bit/s.
Wire rates are available separately from placement and follow the actual
headers on each leg. Packet length and MTU decisions did not change.

The [basis test](../../tests/model/test_traffic_basis.py) places 10 Gb/s on
a link of 10 Gb/s with both fluid and hash forwarding. It checks full
delivery, no congestion and a wire rate of 10.34 Gb/s for the same traffic.
[SRv6 tests](../../tests/model/test_flows_srv6.py) check that adding and
removing headers changes only the wire-rate reading. No timing measurements.

Fluid shares keep their path until the first repeated forwarding state.
The [timed witnesses](../../tests/runtime/test_flow_lane.py) check loss of
1.25 Gb in a transient loop, one of four units lost through two splitting
routers, and a capture that reports a loop while preserving its readings.
Capture checks the installed next hops even when no traffic uses them.
Traffic to an unowned address on a connected subnet drops at the first
router as `ADJ_UNRESOLVED`.
Capture follows encapsulating next hops through the installed IPv6 routes
and SID actions to the next inner lookup.

Placement splits whole units at the configured quantum and shares binding
directions within a priority. The same tests check equal offers passing 5
each, different priorities passing 8 and 2, and unequal offers passing 3
and 9. A timed three-way split loses 0.8 Gb on the first branch, and a failed
demand endpoint loses nothing. A settled run matches clock-free placement
at a half-Gb/s quantum. Binding controlled admission and replay of looped
tables are refused.
