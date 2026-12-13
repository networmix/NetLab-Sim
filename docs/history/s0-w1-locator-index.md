# Locator validation and SRv6 consumers

- Interface validation uses a locator index. An immutable `PMap[(device, locator), block]` travels
  with the committed root and with each batch's staging area.
  `Network.update()` maintains it from the changed devices, which covers
  locator and device removal, replacement and whole-root replacement. Builder
  operations cannot change locators. A failed batch discards its index, and
  `fork()` shares the index of the snapshot it copies.
- Interfaces without IPv6 addresses skip the check; IPv6 checks visit the
  locator entries only. `srv6.add_locator()` rejects a block that covers
  an existing interface address.
- `consumer_index` works out membership changes before
  building a set and returns `old.srv6_consumers` itself when there are none.

The [index tests](../../tests/model/test_s0_locator_consumer.py) exercise
failed batches, forks and replacement. The [benchmark](../../benchmarks/s0_w1_scale.py)
measures consumer lookups separately from a full SRv6 commit.
