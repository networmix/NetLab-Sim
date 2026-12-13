# Agent queries and SR policy invalidation

With `srdb_source=None`, policy validation uses the oracle. With
`srdb_source=('agent', name)`, remote claims come from that agent's
`SrDbView`. Until the registered agent publishes, the view is empty.
The headend still resolves the first entry locally. An advertised path
can remain valid in a stale view after actual forwarding changes.

`srv6.consumers_affected` uses the device components of the existing
`PolicyState.dependencies` for changes to RIBs, neighbors and interfaces where
all changed old/new interface nodes are loopbacks. Positive and negative
queries are both included. A consumer's own device always invalidates it;
a missing policy-state record or empty dependencies keeps the fallback.

Global invalidation remains for device creation/removal/configuration, links,
non-loopback interfaces, SR-DB inventory and policy inputs. The reason is
specific: literal SID lookup scans all owners, including owners absent from
the previous match, while peer/bundle lookup reads both link endpoints without
recording every remote field. The current records do not justify safely
narrowing those categories.

The [invalidation tests](../../tests/model/test_srv6_invalidation.py)
check unrelated edits, endpoint withdrawal and recovery, failed lookups
and a more specific route shadowing a SID. The [agent tests](../../tests/model/test_nht_agent.py)
check which local information reaches the plugin.
