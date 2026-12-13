# Batching network changes

A `Network.batch()` block stages edits to the configuration and its
allocators. A successful block publishes a single delta if the content
changed. Empty and content-equivalent batches keep the existing root.

- Nested batches raise. Exceptions escaping the block discard staged edits and
  restore all tree allocators. Each primitive also journals its writes so a
  caught validation error cannot leave a half-linked interface or consumed index.
- Provisional handles are explicitly invalidated on abort, removed from the
  handle cache, and retain a distinct equality/hash incarnation from later
  entities reusing their generations. Only handles acquired during the batch
  are visited on abort; existing handles remain valid. Escaped RibClients bind
  to their device handle and cannot mutate a replacement after an abort.
- Reads of `state`, device `node`, and `fork()` produce immutable snapshots of
  staged work. Explicit `update(fn)` freezes a snapshot and returns `None` until
  the enclosing commit. These are deliberate freeze boundaries: avoid them in
  every iteration of a bulk build. Leaf interface/link reads do not freeze maps.

Run `converge()` and `place()` after the block. The [batch tests](../../tests/model/test_batch.py)
check commit and abort, [route snapshots](t2b-convergence-boundaries.md)
and [observer dispatch](t2c-committed-root-derivations.md).
