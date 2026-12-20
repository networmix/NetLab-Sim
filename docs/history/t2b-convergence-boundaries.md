# Routing table snapshots in a batch

Each explicit `update` in a batch advances the staged input boundary.
A state read preserves that boundary. The outer commit checks subsequent
edits against the last staged inputs, so a change after an intermediate
update still advances the affected resolver epochs. Run `converge()`
after the batch commits.

Pending RIB operations are folded only for touched `(device, af)` pairs:

- Add/delete use keyed lookups and retain only the final operation for each key.
- A sync discards earlier operations for its client; only clients being synced
  need their existing rows enumerated through `rows_of(client)`.
- Equal upserts and nonexistent deletes are removed from the resulting delta.
- `rib_apply(add=changed_rows, delete=withdrawn_keys)` is called only for a
  nonempty delta.
- The frozen RIB is published into the private staging builder and its pending
  operations are consumed. Repeated reads, unrelated-device edits and another
  AF's edits do not replay it. Previously returned snapshots remain immutable.
- Returning to the baseline row content restores its RIB identity/version,
  including restoring an absent RIB after an add/delete cycle across reads.
  No timestamp/epoch-ignoring `tree_equal` is used for canonicalization.

The [batch tests](../../tests/model/test_batch.py) check snapshots between
edits, including a return to the original rows. The
[snapshot benchmark](../../benchmarks/batch_snapshots.py) measures edits
with explicit state reads. These reads freeze staged changes. They do
not run [convergence](t2c-committed-root-derivations.md).
