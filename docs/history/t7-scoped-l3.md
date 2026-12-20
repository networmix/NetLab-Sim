# Interface-scoped layer 3 derivation

`derive_l3(state, now, targets)` accepts `None` for all devices or an iterable
of targets. Each target is a device name for full-device derivation or
`(device, frozenset(names))` for a set of interfaces.
Overlapping scopes are unioned, a full-device cause takes precedence, and
devices and interfaces are processed in sorted order. The L3 runtime kind
queues individual `(device, interface)` entities and combines their scopes
in one update; device-level configuration changes request the full path.

Each device owns an immutable `l3_interfaces` map of contributions:
CONNECTED/LOCAL rows, neighbor addresses/MACs, point-to-point peer MAC, and
whether the interface is a loopback. This is ownership information in the
tree, not a runtime cache. A missing initial index selects full derivation.

- Row ownership is the interface name in `Route.distinguisher`, so overlapping
  connected prefixes remain independent and LOCAL/RECEIVE rows do not need an
  interface next hop. Previous contributions identify withdrawals after address
  or interface removal. Scoped updates use `rib_apply(add=..., delete=...)`;
  untouched rows retain identity. The full path retains CONNECTED/LOCAL syncs.
- Neighbor replacement touches only the selected interfaces' old/new keys.
  The existing `(interface, address)` key contract is unchanged; the interface
  provides IPv6 link-local scope. Peer configuration, link removal, and bundle
  membership changes invalidate both affected L3 owners.
- Router ID is recomputed for full-device causes or changed/removed loopbacks.
  Ethernet-only scoped work does not enumerate loopbacks.
- Carrier invalidation uses direct interface/peer lookups. LAG invalidation
  selects the affected bundles, rather than every bundle on the device.
  Bundle member discovery uses an immutable `interface_index`: its input-map
  identity certifies membership, and changed interface shards update it at the
  existing `bump_epochs` commit boundary. Pure uncommitted candidates derive a
  correct temporary index from the changed shards too. LAG still processes all
  members of the affected connected bundle component, as required by its rules.

The [scope tests](../../tests/model/test_l3_scoped.py) compare scoped
updates with full derivation and check the resulting fixed point.
