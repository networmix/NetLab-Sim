# Native study windows

`Study.iterations` observes a failure for `horizon` seconds, starting at
`t0`. If recovery is requested it gets a separate window of the same
duration. `Study.process` observes the half-open interval `[0, horizon)`.
Events at the end of a window do not contribute to its measurements.
A budget stop can shorten coverage.

Warm-up runs from `-warmup` through zero. Agents start in a fresh runtime.
For a network with agents, a separate fault-free runtime prepares the baseline
through the observation boundary with its own event budget. For a network
without agents, the converged tree supplies the baseline. An incomplete
baseline cannot establish a full-window result.

Choose `stability='routing'` for unchanged forwarding tables and installed
eligibility, `'programming'` for current resolver results and installed
policies, or `'delivery'` for stable delivery and drops. The default
`'all'` requires all three. Programming also requires no pending carrier,
link aggregation, shortest-path or forwarding work at the deadline.
Periodic liveness events alone do not restart the quiet interval.

Full loss and downtime describe the covered window. Transient loss stops
at the start of the final confirmed quiet interval. Without convergence it
covers the entire observed phase. A settled outage can still lose traffic.
When recovery is requested, the study adds the transient losses from the
failure and recovery phases.

Measurements use the observed intervals even when
the timeline evicts old records. The [window tests](../../tests/runtime/test_study_windows.py)
exercise preparation, deadlines, stability and retention. The
[public time interface](../reference.md#model-time-questions) defines the
statuses and units exposed in model answers.
