# Persistent map sharding

- New maps with at most 512 entries use a one-slot flat dictionary
  representation. Larger maps promote to 256 shards at construction or
  builder publication; they do not demote on removal.
- Storage selection uses `hash((key,)) & (shard_count - 1)`. The tuple hash
  mixes aligned integer keys as well as string hashes. Hashes never order
  output: shard-local insertion ordinals preserve dictionary insertion order,
  including removal/reinsertion, across promotion and Python hash seeds.
  Value-only edits share all order metadata. `sorted_items()` remains the
  canonical key order, and `keys()` retains set-like equality and operations.
- On a sharded map, `set` copies one data shard and the vector. Builders copy each touched shard
  once before publication and detach afterward. Key additions/removals also
  copy the corresponding order shard.

The [map tests](../../tests/model/test_sharded_maps.py) check promotion,
ordering and structural sharing. The [benchmark](../../benchmarks/pmap_scale.py)
excludes construction from its timed operations. Compare results with the
same interpreter and hash seed.
