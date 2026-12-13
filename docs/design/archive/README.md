# Design archive

Frozen copies of the design documents written before the plan moved into this
repository. They retain their last revisions, with local machine paths removed or made
relative, so that every requirement can be traced to its source. They are not current rules: the
[design pages](../README.md) and [docs/roadmap.md](../../roadmap.md) override them,
and their status statements (what is implemented, what can start, test counts,
review outcomes, measurements) describe their own date and older commits.

The project was called NetSim, with the package `netsim`, and from
2026-10-02 NetGraph-Sim (`ngraph_sim`); it is now NetLab-Sim (`netlab_sim`).
The documents keep historical names, source locations and links where they
are portable. Some historical material is not part of this repository, and
nothing current depends on it.

| File | Original name | Content | Revision and date | SHA-256 |
|---|---|---|---|---|
| [network-layer-r17.md](network-layer-r17.md) | `hazy-foraging-cloud.md` | Network-layer design of record: Gates A, B and C | Revision 17 (Gate C implemented), with a rename note of 2026-10-02 | `45a5f1f5d3ab98da001dd212dfcb05610847a959316968bb2a62585ae7775b3a` |
| [protocols-r8.md](protocols-r8.md) | `netsim-protocols.md` | Open/R and BGP design and plan; slice table §15.9 amended by §16.9; S0 delivery in §17 | Revision 8, 2026-09-27, with S0 updates of 2026-10-02 | `40c63a2e79efd8831a181903d14b42d325a72ddb1e787d4a52c3cf511c5b3c6c` |
| [routing-policy-r4.md](routing-policy-r4.md) | `routing-policy.md` | Routing-policy language and hooks | Revision 4, 2026-09-27 | `7a5ff447664f7ba03fa158520c0802b883a691b05468bb52efc3a91a3dec3bb9` |
| [routing-policy-reviews.md](routing-policy-reviews.md) | `routing-policy-reviews.md` | Review passes that produced routing-policy revision 4 | 2026-09-27 | `95783a8bfe848698099ab34c18a74d784782f95d0f753d1bd189e4c1f5dd2ac1` |

Within `protocols-r8.md`, later sections override earlier ones (§16 over §15,
§15 over the body). `routing-policy-r4.md` links to its review record by its
original file name, which is kept here.

To check the copies, run `shasum -a 256` on the four files in this directory
and compare with the table.
