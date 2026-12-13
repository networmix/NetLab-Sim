# Routing domains and transit

The shortest-path oracle now excludes a router for a flow when every domain
holding the router bars transit and none holds an endpoint of that flow.
The flow keeps its eligibility context at every hop. Each router computes and
installs its contexts together using its local SPF and FIB timers. The router
installs them for configured endpoint pairs, independently of demand rates.

The [native witnesses](../../tests/runtime/test_routing_domains.py) reproduce
the three-router case. The unrestricted oracle delivered 10 Gb/s over the
shorter middle path. With transit barred, the direct link delivers 4 Gb/s
and its failure reduces delivery to zero. A separate timing witness records
the first report at 1.0625 s, the replacement at 1.8125 s and 8.125 Gb lost.
Other witnesses check two flows reaching the same router with different
eligibility, overlapping domain membership, and a scoped forwarding loop
with or without traffic. Starting traffic on a disconnected link does not
change the 1.75 s failure deadline or its 5 Gb of loss.
If an address gains an owner, each router follows its previously installed
endpoint selection until its FIB deadline. The 4 Gb/s path in the ownership
witness stays in use until 1.375 s, then changes to the 10 Gb/s path.

This delivery covers the native shortest-path oracle. It does not add a
model adapter or isolate protocol-specific underlays. No throughput benchmark
is claimed.
