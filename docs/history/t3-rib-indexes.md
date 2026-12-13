# Routing table indexes

`RibState.rows(prefix)` returns the stored tuple of candidates in rank order.
`rows_of(client)` materializes the client's rows in key order. The client
index is a persistent map keyed by client identity and then by row key.
A client identity includes both name and instance.

The [routing tests](../../tests/model/test_routing.py) check indexed reads
and compare forwarding, placement and route events across initial convergence,
failure and restoration. The [index benchmark](../../benchmarks/t3_rib_index.py)
measures prefix lookups separately from client synchronization.
