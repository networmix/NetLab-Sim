# Scheduling deadlines

`Kind.pending[entity]` stores a deadline and a ticket. Tickets increase
within a scheduling stage. They distinguish entries with equal deadlines
and invalidate old heap entries. Retry bookkeeping keeps the original
ticket so it cannot resurrect newer completed or cancelled work.

A stage rebuilds its heap when stale entries outnumber live ones.
Superseded stage events remain in the engine queue until dispatched and
then do no stage work. Dispatching them still consumes the event budget.

The [pipeline tests](../../tests/runtime/test_pipeline.py) check replacement,
cancellation, retry and heap compaction. The [deadline benchmark](../../benchmarks/verify_pending.py)
can also exercise carrier debounce, which includes derivations and delta
dispatch in addition to scheduling.
