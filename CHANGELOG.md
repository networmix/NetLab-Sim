# Changelog

## 0.2.0 - 2026-12-13

- **BREAKING — Public interface**: The public interface is
  `netlab_sim.frontend` (`run`, `Outputs`, `GateRequest`) and the
  `netlab-sim run` command. The engine, network model, runtime, agents and
  native study moved to internal modules (`netlab_sim._core`, `_model`,
  `_runtime`, `_agents`, `_study`, `_adapter`), and `netlab_sim` no longer
  re-exports the engine. They have no compatibility promise. The Python
  modules `netlab_sim.cli`, `netlab_sim.resources` and
  `netlab_sim.exceptions` are no longer public. The `netlab-sim run`
  command remains available.
- **BREAKING — Adapters removed**: The SONiC CONFIG_DB adapter and the
  NetGraph-Core graph adapter (`edge_arrays`, `build_graph`) are gone.
- **BREAKING — Capacity rounds down**: A link's capacity holds only whole
  units of the resolution, so 2.5 at resolution 1 carries 2 instead of 3,
  and Sim agrees with the replay of its recorded tables. A positive capacity
  below one unit, also after a partial circuit cut, is refused at the link.
  Offers still round up. The internal native placement follows the same
  rules: it refuses a positive capacity below one unit at its link, keeps
  zero for an unavailable direction, and rounds offers up, so 0.125 at a
  step of 1 sends one unit instead of none. Exact rates and speeds stay
  exact until they are counted, so a rate of 1/10 at a step of 1/10 is one
  unit.
- **BREAKING — Time run options**: `run` no longer takes `quiet`. A run
  converges only after a final quiet interval of at least the question's
  `quiet_time`, and the run record states that value. The interval starts
  at the last model event or forwarding change, so an event that changes
  no forwarding, such as a backup link coming back, also restarts it. Process faults
  follow the seed written on the question, with no seed passed by Sim.
  `Outputs` refuses a non-boolean `delivery`, a string or other
  non-sequence `tables_at` and a boolean or non-finite offset when it is
  built. The frontend no longer exposes its own time
  result types (`TimeResult`, `TimeRun`, `Loss`, `Peak` and the others);
  `run` builds NetLab-Model's result directly. `Result.native` holds
  `((link, from, to), load)` pairs.
- **BREAKING — Internal model and runtime**: Failure sets keep names with
  commas apart and take only a sequence of names, not a string, set or
  iterator. A renewal process
  takes `time_to_failure` and `time_to_repair`, each with one `mean` and one
  `distribution`, and refuses unknown or contradictory settings. A schedule
  takes only `FaultEvent` objects. Demands refuse a boolean or non-numeric
  rate, an unknown mode and a non-integer flow count before insertion.
  `add_p2p` and `add_lag` stage all their edits or none, refuse a device of
  another network, and `add_lag` takes member names as an ordered sequence.
  Address conversion, packet templates, routing table access, interface
  forwarding flags and load-balancer hashes require IPv4 or IPv6. A MAC
  address needs one complete spelling. Next-hop and segment-list weights
  must be whole numbers; hash selection gives the rounding remainder to the
  last member with a positive weight, and the unused hash mode and bucket
  options are gone. Engine and
  network shortcuts that only forwarded are gone (`env.timeout` and the
  other factories, `net[name]`, `device[name]`, `admin_down`,
  `admin_up`, `Simulation.retry`, `Simulation.reset_agent`,
  `Study.enumerate`, `RibState.candidates`). Names no longer carry units
  (`queued_size`, `size_limit`, `header_size`, `srh_size`, `total_length`,
  `transient_loss`, `warmup_time`), study rows use `offered`, `delivered`
  and `lost` and state their units once in `units`, without `capacity_unit`
  or `loss_unit` in the metadata, and the empty `cost_distribution` and
  `failure_trace` are gone. SRv6 support checks are `check_behavior` with
  `SUPPORTED_BEHAVIORS` and `SUPPORTED_FLAVORS`. Flow labels use one
  label domain seed, and the forward step reads encapsulation settings and
  peer addresses only through the declared device view.

- **Model time questions**: `netlab_sim.frontend.run` accepts bound time
  requests and returns an attachable model result with typed time tables,
  optional delivery rows and
  recorded forwarding documents. The optional `model` extra needs no
  NetGraph. The native oracle also accepts explicit per-egress IGP weights.
  Contiguous drops keep one mitigation timer, and failure groups do not
  set routing timers. Captures contain forwarding routers only.
- **Time coverage**: Attached time results report incomplete baseline
  preparation, event budget exhaustion and an uncertified final stable
  interval without inventing measurements outside coverage. Delivery rows
  split only where the network or its placement changes: a fault that leaves
  forwarding unchanged, or a second task that leaves the effective drain unchanged, adds none.
- **Model time offers**: Time answers can change for small positive demands.
  NetLab-Model rounds rate times scale up once to whole quanta, so a positive
  offer below half a quantum now counts as one quantum instead of zero.
- **Maintenance gates**: Model time questions run bound plans and call the
  supplied gate with the current cases and the candidate action. A wait or
  refusal keeps typed evidence for each blocking question. A refusal keeps
  the covered prefix.
- **BREAKING — Model time answers**: The `model` extra requires
  `netlab-model>=0.3.0,<0.4` and no longer accepts 0.2. NetLab-Model
  refuses per-demand `exclude` on time questions. A `TimeRunResult` from `run` has no `case`:
  NetLab-Model writes each run's source case, with the causes active at
  zero, their joint consequences and the chance or count. An outage active
  at zero therefore appears in the case of every run, the control's included.
  An `outage_start` or `outage_end` event names its cause as
  `{cause: {failure, effect, element}, interval}`; the `target` key is gone.
- **BREAKING — Maintenance gates**: Ask each gate question on the proposed state
  with `base=call.candidate_case`, and record a refusal with
  `gate_refusal_reason(question, error)`. The cases handed to a gate carry the
  active faults after every change, including faults that leave forwarding
  unchanged: a running gate sees such a fault arrive, and work waiting on the
  gate can start once it clears. NetLab-Model's resolver makes every such
  case, the empty one before any change included, so each names the model
  it came from, and NetLab-Model refuses a nonempty one as the base of
  another model.
- **BREAKING**: `netlab-sim run` runs NetLab-Model time questions, no longer
  NetGraph scenarios. It writes one checked answers document for the selection
  by default. Use `-r FILE` to choose the path, `-r -` for stdout or
  `--no-results` to run without a document. For a gated plan, use `netlab run`.
- **BREAKING**: Removed `netlab_sim.adapters.ngraph`, the `SimStudy` workflow
  step, `Study.from_scenario`, `Draws.from_policy`, `Process.from_policy`,
  `Process.from_network`, `Draws.replay`, `Schedule.replay` and `Study.replay`.
  `StudyResult.to_dict()` replaces `to_ngraph()` for detached JSON-safe snapshots.
  `srv6.policy_status(state)` no longer takes `capacity_unit`.
- **BREAKING**: Directed placement loads, utilization and capacity clipping
  use payload rates. `PlacementReport.wire_offered` and `wire_carried` give
  frame rates including headers. Reported capacity is effective capacity.
  A direction with zero capacity carries no traffic and reports zero utilization.
- **BREAKING**: Removed `Network.set_capacity_model`, `flows.LOSSY`,
  `flows.UNCONSTRAINED` and `PlacementReport.model`. Capacity now limits
  delivery by default. `flows.walk_class` no longer takes `residual` or `scale`.
- **BREAKING**: Placement uses the configured `q`, lowest-numbered priority
  first, and whole-unit sharing at congested directions with `admission='none'`.
  `admission='controlled'` refuses binding capacity. A failed demand end is
  excused rather than counted as lost. `DemandResult` exposes the offered
  and excused rates and attributes edges even when demands share a class.
- **Forwarding**: Only the shares that revisit a router are lost in a fluid
  loop. Load includes each closing direction once, and
  `Timeline.forwarding_at()` reports installed next-hop cycles even when
  they carry no traffic, including cycles through encapsulating next hops.
- **Forwarding**: Connected routes drop an unowned destination at the first
  router as `ADJ_UNRESOLVED` instead of sending it to the peer.
- **Timing**: A device's FIB update timer starts when a new routing table
  is ready. Both address families install together. A newer ready table
  replaces the pending one without moving the deadline.
- **Timing**: The native oracle supports per-device `spf_delay`. Changes
  learned while SPF waits join the pending computation.
- **Routing**: Native routing domains constrain shortest paths by flow.
  `transit` defaults to `False`. Routers install the forwarding for configured
  endpoints before traffic starts. Each router uses its local domain's SPF
  delay, and overlapping memberships must agree on that delay.
- **Failures**: A failed device stops carrying traffic immediately. Its
  incident links leave the oracle's view at their separate reports. If no
  endpoint reports the failure, the device keeps its tables.
- **Timed faults**: Schedules retain the original cause of circuit outages and
  support routing-transparent drops with per-element mitigation.
- **Maintenance**: Timed drains support `exclude`, metric increases and
  `last_resort`. Studies run plans with windows, limits, order and caller gates,
  or run each work item alone.
- **Study coverage**: Metrics report the requested horizon apart from covered
  time, the directional peak and the last FIB update. Events at the end of a
  window do not contribute to its metrics.
- **BREAKING**: Configure forwarding-table installation with
  `fib_update_time` and local repair with `local_repair`. Local repair prunes
  an installed member at local detection.
