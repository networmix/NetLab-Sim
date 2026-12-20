# Next-hop tracking and installed forwarding

A next-hop tracking query asks what the routing table can resolve. The
installed lookup reads the programmed forwarding table. With a pending
forwarding update these answers can differ.

- `nht.resolve(ctx, policy, key, *, exclude_rows=frozenset(), input_epoch=...)`
  is a pure RIB question. Exclude the prospective candidate's own `RowKey`
  together with withdrawn rows. Its own exclusive covering prefix produces
  `SELF_COVERED`; excluding a recursive dependency instead produces
  `UNRESOLVED`. A failed prospective query that encounters a loop
  can report `LOOP_DETECTED`. Default permission comes from
  `NhtKey`, independently of device policy. Connected-only includes connected,
  local and explicit interface next hops.
- `routing.resolve_candidate(...)` shares the existing resolver's group,
  recursion, adjacency, substitution and weight logic. Its exclusion overlay
  probes the existing prefix index without copying or scanning the RIB.
- A raw `nht.register` stores a new registration without an answer. Call
  `nht.refresh` before publication if the first published tree must include
  the answer. Agent registration through `AgentOutput` already does this.
- A resolved next hop reports the selected route's metric when all supporting
  rows come from the same IGP or link-state client. A mixed-source result
  can remain eligible with `COST_UNAVAILABLE`. A metric change can trigger
  a notification even when the forwarding table stays unchanged.
- Resolver input commits refresh existing registrations immediately, after SR
  policy validation, so delayed FIB programming does not delay RIB answers.
  FIB derivation recomputes registrations for the consumed family as well.
  NHT-only edits never advance resolver epochs or mark unrelated rows pending.
- `Device.nht_client(client)` exposes `register`, `unregister`, `result`,
  `resolve` (including exclusions), and `installed`. `nht.installed` is also a
  pure helper for constructing a `LookupView`; it reports the actual FIB
  version, processed epoch, installed legs and `PENDING` independently of the
  RIB answer. Supply `interface_generation` for incarnation-bound scopes.
- **Notification identity:** compare individual registration results by `is`.
  Cost, eligibility, source, legs, reason and dependency changes replace the
  result. An epoch-only refresh preserves it. `NhtTable.input_epochs[af]`
  records the latest checked epoch; a retained `NhtResult.input_epoch` records
  when that semantic answer was produced. A direct `nht.resolve` always stamps
  the supplied epoch. The table itself can therefore change without waking a
  registration whose answer is identical.

The [tracking tests](../../tests/model/test_nht.py) compare the two queries
and check registration, exclusions and changes of epoch.
