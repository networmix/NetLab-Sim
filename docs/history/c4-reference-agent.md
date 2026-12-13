# Reference link-state protocol

- Register `Network.add_agent(device, ReferenceAgent(ReferenceConfig(...)))`.
  The client is `ClientId('ref', 0)`, distance 115, protocol origin 20,
  `link_state=True`. Configuration is frozen in `AgentConfig.params`.
- Defaults: port 6999, hello 1 s, hold 3 s, refresh 10 s, max age 30 s,
  session timeout 5 s, run/processing delay 1 ms. Router IDs must be unique.
- Hellos use scoped IPv6 link control even when only IPv4 forwarding is
  enabled. The receiving interface and advertised router ID identify the
  neighbor; the peer must echo our ID before adjacency is usable. Interface
  DOWN removes it on the subscribed run; physical-send rejection does not.
- Both peers initially open sessions. The lower-router-ID initiator wins;
  new retained sessions synchronize the full LSDB. Floods batch records in
  `LsUpdate`, over sessions only. A rejected session send aborts the session;
  discovery retries the lower-ID open and performs full synchronization.
- Frozen `Lsa`, `Hello`, `LsUpdate`, `ReferenceState` and body records live
  in [the reference agent](../../netlab_sim/_agents/reference.py). Three LSA kinds per origin: ADJACENCY,
  PREFIX, SID. Adjacency advertisements carry interface **indices**, never
  remote interface names; they also carry AF eligibility. Prefix metrics
  are zero, matching the oracle's cost-to-origin semantics.
- Sequences seed from simulated time on initialization, then increment.
  A newer self LSA triggers fightback above its sequence, including after a
  restart in the same timestamp. An empty body is a seq+1 purge. Absolute
  `originated_at + max_age` expiry removes records, including purges;
  duplicates and forwarding do not extend expiry. Expired in-flight copies
  are rejected even after their record has been removed.
- SPF compares semantic bodies, ignoring versions/timestamps. It requires
  reciprocal, family-eligible edges and computes ECMP. Hello refreshes keep
  the exact state identity. LSA refreshes retain routes and SR view identity.
- Initial/restart route output syncs both AFs, including empty families.
  Subsequent equality emits no operation. At most 8 changed row operations
  (delete count + add count, configurable `delta_limit`) use delete/add;
  larger changes sync. A replacement counts as two operations.
- Learned `SrDbView` owners/peers are **decimal router-ID strings**. Locators,
  IPv6 endpoint /128 claims and local SID behavior/structure/flavors/oper
  arrive through SID LSAs. Interface names stay local, so learned policies
  use literal SIDs, not remote interface-name symbols. No oracle fallback.

The [protocol tests](../../tests/agents/test_reference.py) exercise discovery,
flooding and forwarding. The [locality tests](../../tests/agents/test_locality.py)
check the information available to the agent.
