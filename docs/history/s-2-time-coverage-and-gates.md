# Time coverage and maintenance admission

Time runs distinguish an incomplete baseline, an event budget stop and a
full horizon with no certified final stable interval. A capture refusal
does not invalidate the measured interval. The requested horizon is always
kept apart from coverage.

The model binds the tasks and resolves their actions together with faults
and mitigation. Sim schedules admission and calls the supplied gate with
the current and candidate cases. No static solver is needed by the simulator.

The 50-ms diamond loses 250 Gb/s × ms. When the horizon ends at 50 ms, the
installation is outside coverage, and the observed peak remains 5/11.
On three 10 Gb/s paths carrying 8 Gb/s of gold traffic, the one-more-cut gate
allows one drain at a time. The three 60-second works start at 0, 60 and
120 seconds with no loss. Adding outages that leave no path for ten seconds
loses 80 Gb while preserving the start sequence.

The [model adapter tests](../../tests/adapters/test_model_frontend.py)
check attached results. The [standalone command](../reference.md#standalone-command)
writes answers by default and refuses a plan that requires a gate.
