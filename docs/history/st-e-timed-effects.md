# Timed faults, drains and maintenance

Explicit schedules now retain the authored physical cause in the registry
trace. Selecting its member circuits still produces the same loss. Losing
two 25 Gb/s circuits of three twice for 10 s leaves 25 Gb/s available and
loses 500 Gb from a 50 Gb/s offer. Drops are separate from
carrier failure. In a diamond carrying 10 Gb/s, a dropped router with a 30 s
monitor loses 150 Gb before hard withdrawal diverts all transit.

Timed drains withdraw installed members, raise advertised metrics, or mark
last-resort paths. Hard withdrawal of one side of the diamond loses no
transit, while a demand sourced by the excluded router loses its 120 Gb
offered during the drain. A plan's callback sees the effect of earlier
admissions at the same instant. Work already running keeps its end when a
gate breaks.

Studies report the requested horizon separately from the half-open interval
they observed. A FIB installation at the horizon cannot raise that window's
peak or certify convergence. Timed effects and these boundaries are covered
by the [native timed-effects tests](../../tests/runtime/test_event_lane.py).
The native executor does not read model documents or evaluate a NetGraph
analysis. No comparative performance measurement is claimed.
