# S-4 — Model documents and native time studies

NetLab-Model is the document input for time studies. A native Python study
takes a `Network`, and its explicit cases and schedules take native link and
device IDs. The scenario reader, workflow integration, old failure-policy
constructors and result-step readers are gone. `StudyResult.to_dict()`
returns the detached native snapshot, with flow rates in bit/s. CSV and
typed model answers are unchanged.

The old wheel failed to import its scenario adapter when installed beside
NetGraph's head (`e7f38b6`). It reached a workflow module that the head no
longer ships. It also tried to run its command when imported as
`netlab_sim.__main__`. The updated wheel imported all 46 modules in four
fresh environments: Python 3.13 and 3.14, each with the base package or its
`model` extra, and the same NetGraph head. A separate base-only environment
on each interpreter ran a native study without Model and refused to run a
model document with the missing-extra diagnostic.

Each co-installation passed the same 33 targeted cases. In a model, a
12-unit pairwise offer to three destinations delivers 4 to each, and a
multi-end pool is refused. Native SRv6 studies retain policy observations,
event and CSV values, and the decrease from 100 Mbit/s to zero when a bundle
member fails and the policy goes down. Native window and renewal results
keep their previous meanings. The
[study repeatability test](../../tests/runtime/test_study_windows.py)
still checks the same export fingerprint.

The [Core tests](../../tests/adapters/test_core.py) check all seven arrays
and distinguish a single cut from the loss of all directions of a bundle
below its minimum membership. With Core head `42a70ac`, `build_graph()`
now constructs the integer-unit `Graph` directly. Its edge IDs and mask
are in Core edge order, not original input order. The installed diamond
has four nodes and ten directed edges. At quantum 2, the 9 bit/s link
rounds to 5 units. R1 reaches R4 through R3 with cost 5. Cutting R3–R4
moves it through R2 with cost 11. The tests verify each edge's capacity,
endpoints and cost, plus the mapped IDs and mask.

A native fork retains SONiC's source spelling and omissions. Core costs
come from the sending L3 interface, including the bundle's own metric
when a port is a member. In a separate diamond with a direct bundle of
cost 9, both Core and the simulator use R1–R2–R4 at cost 5. The Core-free
array tests distinguish sender from receiver metric, per-wire capacity,
an immediate link failure and an unusable peer. The bridge exports
configured costs without drain increments.

After those corrections, the Python 3.14 repository check passed lint
and type checking, then ran 2,035 passing tests with 96.26% coverage. Its
7 skips were the three benchmark-only cases and the four tests requiring
optional Core. Those four passed with the installed Core wheel in the
64-case focused run against the corrected checkout. The four-environment
wheel matrix above was run for the initial Core port.

Model time requests still do not configure SRv6 or run explicit pins or
multi-end pooled demands. The [roadmap](../roadmap.md#deferred) names the
study that would make each addition useful and what Model would need to
supply. No performance comparison was made.
