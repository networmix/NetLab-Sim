# Prefix lookup and timeline retention

Prefix lookup and insertion use shifts. Lookup uses the low bits of negative
and oversized integers. Insertion rejects negative and oversized keys and
prefixes with host bits set. A stored `None` is distinct from a miss.
The [prefix tests](../../tests/model/test_lpm_scale.py) compare direct lookup
and iteration.

The native timeline defaults to 10,000 records and 100,000 events.
After recording a commit and applying retention, each list holds fewer
than `max(64, limit // 8)` entries above its limit. An observer can see a
larger list while receiving a batch before trimming. Set a limit to
`None` to keep the corresponding history.

Per-edge series depend on retained events. The
[retention tests](../../tests/runtime/test_timeline_retention.py) check the
default and explicit limits.
