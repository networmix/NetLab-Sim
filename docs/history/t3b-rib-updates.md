# Route ownership and incremental updates

A routing client may delete only its own rows. `delete_routes` checks all
keys before applying any deletion. A foreign key causes rejection even if
the corresponding row does not exist. This rule also applies in a batch.

A single-row edit updates the affected client and prefix maps. Synchronization
replaces that client's rows and reuses unchanged routes. Missing deletions
and identical updates preserve the routing table if nothing else changed.

The [routing tests](../../tests/model/test_routing.py) exercise mixed keys
inside and outside a batch. The [update benchmark](../../benchmarks/t3b_rib_updates.py)
separates individual mutations from full client synchronization.
