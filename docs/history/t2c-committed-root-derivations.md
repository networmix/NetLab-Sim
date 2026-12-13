# Derivations and observer dispatch

A batch is one commit of builder and pure update operations. `converge()` and
`place()` reject active batches with `RuntimeError`, respectively:

```text
converge() inside batch(): commit the batch first
place() inside batch(): commit the batch first
```

The check happens before either method reads or derives staged state. Catching
the error within the block permits further edits; letting it escape aborts
the batch and invalidates provisional handles. Run derivations after commit.

An `update(fn)` callback sees the pending input epochs. Its own changes also
participate in epoch maintenance. A change to either routing table invalidates
both address families.

After a commit, every observer in the registration-order snapshot runs, even
if another raises. Exceptions are collected locally; the first is re-raised
after all observers finish and the nested-update guard is cleared. Observer
failures never roll back the root or starve subsequent observers. This covers
single operations and batch publication, including the runtime's pipeline
and timeline hook.

The [batch tests](../../tests/model/test_batch.py) check rejected derivations,
callback changes and publication when an observer raises.
