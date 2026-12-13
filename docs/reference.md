# Reference

Details of answering model time questions that are too long for the README.

## Model time questions

Install `netlab-sim[model]`, which requires `netlab-model>=0.3.0.dev1,<0.4`.
Importing the simulation core does not load NetLab-Model or NetGraph.

```python
import netlab_model as nm
from netlab_sim.frontend import Outputs, run

model = nm.read_model("diamond.yaml")
request = nm.ask(model, "loss")
result = run(request, outputs=Outputs(delivery=True, tables_at=(0, 0.06)))
answer = nm.attach(model, request, result)
(study,) = answer.studies  # one named or healthy study in this question
print(study.value("lost", 1), study.value("downtime", 1), study.value("peak", 1))
```

`run` accepts a bound `loss_over_time` request. It starts every run on the
settled model, then applies the starting case, outages and process faults on
a shared clock. NetLab-Model draws each occurrence's process faults from the
seed written on the question; `run` takes no seed of its own. It uses the model's rates and positive explicit
`units.resolution` to count whole units. Capacity and delivery use the
same traffic basis. A link's available capacity rounds down to whole
units: 2.5 at resolution 1 carries 2. A positive capacity below one unit,
including what a partial circuit cut leaves of a link, is refused at that
link's `capacity` with the rule `range`. The adapter takes the bound numbers as given, including
the exact binary value of a float. It schedules timers in rational seconds
and converts back to model units without a decimal-text round trip.
NetLab-Model resolves the effects of active causes.
A carrier-up drop keeps routing up until its monitor triggers mitigation.
Adjoining or overlapping drops of the same target keep one monitor deadline.
A gap ends the episode and releases its mitigation. SPF uses the forwarding
domain's timer, regardless of failure groups on the same routers. The
simulator uses the module's allocated offer for each leaf. A local repair
prunes a dead installed member at that router's detection.

Each `TimeRunResult` identifies its run by the study, case, and occurrence or
undrawn control. Sim does not describe the case: NetLab-Model writes each
run's source case from the bound request, with the causes active at zero,
their joint consequences, and the exact chance or draw count. The run record
reports the asked horizon, covered interval, status, units, precision and
requested snapshots.
`loss` integrates each leaf's shortfall in rate × time units. `downtime`
counts the union of short intervals for each demand, after summing its
leaves. `peak` retains the exact utilization and all directions tied at the
first attainment. `convergence` distinguishes the last FIB update from the
start of the final stable interval. `events` gives the causes and effective
transition at each change. Every event that names a scheduled outage
names its cause as `{failure, effect, element}` with the outage's authored
interval. For an outage `cut` of link `B-D` from 20 to 90, both
`outage_start` and `outage_end` carry
`{cause: {failure: cut, effect: down, element: {link: B-D}}, interval: [20, 90]}`.
An outage active at zero is an event at zero, and NetLab-Model also lists
its causes in the source case of every run, the control's included. A
mitigation event keeps the cause that armed the monitor, even when adjacent
or overlapping outages form a longer continuous drop. Sim's `Result.native` keeps the last covered
interval's carried loads, in study and run order, as `((link, from, to), load)`
pairs for every direction. Optional `delivery`
rows include offered, delivered, excused and lost amounts by cause. A new
delivery interval starts only where the network or its placement changes.

The horizon is exclusive. An event precisely there contributes no loss,
peak or convergence. Convergence starts at the last model event or
forwarding change within coverage, whichever is later. If neither occurs,
the interval starts at zero. A model event that changes no forwarding,
such as a backup link coming back, still restarts the interval; table
captures and the reports at the end of coverage are no events. The
interval must have positive duration and last at least the question's
`quiet_time` (0 when omitted), which the run record repeats. A run whose
last change is at 50 ms of a 100 ms horizon converges at 50 ms under
`quiet_time: 50` and not under `quiet_time: 51`; one whose idle backup link
returns at 8 s of a 10 s horizon does not converge under `quiet_time: 3`.
If forwarding is still changing at the horizon, or the final quiet
interval is shorter than `quiet_time`, the run reports `deadline_exceeded`
and keeps the full covered measurements.

`baseline_iterations` bounds the clock-free preparation of each run (20
passes by default). If it does not reach a fixed point, the run reports
`incomplete_baseline`, with coverage `[0, 0)` and no interval readings or
peak. An optional `event_budget` bounds dispatched simulation events per run,
after preparation. If the next timestamp cannot be completed within that
budget, Sim reports `budget_exceeded` and measures only up to, but not
including, that timestamp. An exhausted budget does not shorten a window if
there are no more events inside it. The requested horizon stays unchanged
and offsets outside actual coverage receive the stop reason. Check `TimeRunResult.covered`
before using a measurement that needs the full horizon.

Sim uses the exact numbers supplied by NetLab-Model. A model float means
the shortest decimal spelling that reads back to the same binary value.
NetLab-Model multiplies each demand's rate by its scale and rounds the offer
up once to whole quanta. Sim uses that offer without further rounding.
A Python float passed separately, such as a capture offset, keeps its
exact binary value. Sim returns whole quantities as integers and exact
nonintegral reductions as fractions. NetLab-Model checks time rows at
attachment and when building the answers document.

`Outputs` checks its values when it is built: `delivery` is `True` or
`False`, and `tables_at` is a sequence, not a string, of finite numbers,
not booleans. A wrong value is refused with its field and position, such
as `outputs.tables_at[1]`. Each distinct `Outputs.tables_at` offset must be
in `[0, horizon)`, in model time units. A capture sees the installed forwarding after that instant's
events. A usable capture names a record in `TimeStudy.records`. The record
includes forwarding-router identities, the routed case, next hops and
weights, and whole-unit offers. Soft drains in force are recorded in
`case.drain.soft`, including the sending end of a drained direction. Give that record under
`results` to `netlab_model.build_results` or `read_results` and name it in a
recorded-table placement. A capture that cannot be recorded, such as a
transient loop, keeps its unavailability reason without changing the time
measurements. Insufficient link capacity does not make a table unavailable.
Replay applies link capacity to the recorded offers.

An event's effective drain change names the hard and soft targets in force.
The model's drain policy determines their metric changes and last-resort
behavior, so the event does not repeat those actions. Releasing the last
drain records empty target sets.

The adapter supports one routing domain, shortest paths with equal shares or
a complete positive explicit weight vector, singleton endpoints per
resolved leaf, and controlled admission when it does not bind. It refuses
incompatible inputs, including automatic quantum planning, multiple domains,
pinned or TE routing, multi-end `combine` demands, binding controlled admission,
active zero metrics, positive asymmetric wire capacities and directional
carrier-down faults. NetLab-Model refuses per-demand `exclude` when binding a
time question. Model time questions do not configure SRv6 locators,
SIDs, policies or steering. A multi-domain refusal identifies the routing
domains, not overlapping failure groups. When whole-unit capacity sharing
does not settle, the refusal identifies the priority, claims and links
involved. Delivery-only drops and directional loads
are separate from directional carrier failure.

### Traffic accounting

Loads, capacity and utilization use the model's payload rates. A direction
with zero effective capacity carries nothing and reports utilization 0.

Lower priority numbers are served first. At one priority, all sources send
their offers on the installed forwarding. A binding direction gives each
next unit to the claim with the greatest ratio of arrivals to one plus the
amount already passed. An exact tie goes to the claim whose name sorts
first. For example, offers of 4 and 12 on 12 pass 3 and 9 at resolution 1.
Within a claim, Sim divides the passing units among its sources, then among
each source's entries, by the same rule. The same rule splits units among a
group's next hops using their weights. An exact next-hop tie goes to the
next router whose name sorts first. Controlled admission is supported only
when no direction binds. Sim refuses binding controlled admission, naming
the direction and claims.

A failed source or destination excuses its own traffic immediately. Excused
traffic does not contribute to loss or downtime. An outage at a transit
router or link does not excuse the demand.

A route to a directly connected subnet forwards only to an address that the
peer owns on that link. Otherwise the traffic is dropped locally. IPv4
network and broadcast addresses on prefixes shorter than /31 are not
forwarded.

An arriving share that revisits a router is lost after charging the closing
direction once. Other shares keep going. If the assignment of histories at a
merge can change where shares loop, the run is refused and names the router
and demand.

### Maintenance and gates

List-form maintenance runs the bound plans together. At each change, work
ends and scheduled faults take effect before pending work is tried.
Decisions competing for a limit keep their causal order. A wait refers to the
effective case reached at its turn. Among observations with no outstanding
predecessor, the journal orders rows by typed target, event kind and cause.
Consecutive independent starts share an effective change. A wait separates
the starts on either side of it. Terminal rows use the same ordering.
Duration, windows, limits and order come from the bound request. Numeric
task ranks are compared exactly. Map-form maintenance runs one task per
study without using its plan's gate, windows, limits or order. A work item
whose scheduled end equals the horizon fits the window and is not reported
as still running. Its end event, like other events at the horizon, is outside
coverage.

Pass a callable as `run(request, gate=gate)` for a gated plan. It receives a
`GateRequest` with the distinct bound static question names, exact offset in model
units, and the effective failures and drains before the candidate. It also
receives the work admitted earlier at that instant, the candidate and its
resolved action, and the effective case if the candidate is admitted.
When checking the policy of running work without a candidate, the candidate
and its action are absent and both cases agree. Each case carries its active
faults as `causes`, also those that leave forwarding unchanged, such as one
rail of a two-rail link: a gate resolves its own failures together with them.
NetLab-Model's resolver makes every case, so each names the model it came
from; ask on that model, as NetLab-Model refuses a nonempty case as the base
of another model.

The callback returns NetLab-Model's `GateResult`, a tuple with one entry
per blocking question. Return `()` if every question holds. Ask each question
on the proposed state with
`netlab_model.ask(model, name, base=call.candidate_case)`. Use
`netlab_model.gate_violations(answer)` for a violated bound and
`netlab_model.gate_refusal_reason(name, error)` for a refused ask or bound.
A refusal of measured cases keeps the quantum and the failed cases. A refusal
before measurement keeps where it is in the model. A candidate waits on
violations.
If an active policy is violated, running work finishes but no new work starts
while the violation persists. A refusal stops the run before that instant
and keeps all blocking entries with the covered measurements and captures.
An exception raised by the callback propagates unchanged. A budget failure
inside the callback does not set the simulator's run status. A time question
has no authored loss or utilization bound.

Without a callback, a gated time question is refused at the plan's gate
field. For a model containing gated or static questions, use `netlab run`,
or use `netlab-sim run MODEL --question NAME` to select only ungated time
questions.

### Standalone command

Repeat `--question NAME` to select questions. With no selection the command
runs all questions. NetLab-Model orders the questions and builds the shared
`netlab-answers/2` document, including the module and simulator versions
for an answer from Sim. Read the document with
`netlab_model.read_answers` without loading the input model.

The default path is `<model_stem>.answers.json` in the current directory.
Use `-r FILE` or `--results FILE` to choose another path, and `-r -` to
write only to stdout. `--no-results` runs and checks the selection without
building a document and cannot be combined with `-r`.

All selected questions must answer and the document must pass validation
and UTF-8 encoding before publication. The command replaces a destination
file atomically and preserves an existing regular file's permission bits.
A new file gets the process's default permissions. The staged data is
private to the owner until the final mode is set just before replacement.
An interruption during writing removes the temporary file. An interrupt
immediately after its creation, before cleanup is registered, may leave
a temporary file. A refusal leaves an existing destination unchanged and
prints no answer document on stdout.
A stdout write error exits with status 1. Bytes already accepted by the
reader cannot be taken back. An `incomplete_baseline` run fails the whole
selection and names its question and status on stderr. It also fails with
`--no-results`. A `deadline_exceeded` run still reports its measured
window. The command exits with 0 for success, 1 for a refused or failed run,
2 for invalid arguments and 130 on interruption.

With NetLab-Model, NetGraph and the wheel build tools installed in the
worktree venv, run `bash .superset/check-model-adapter.sh`. The lane builds a
local Sim wheel without fetching dependencies and checks attachment, answers
publication and recorded-table replay without skipping adapter tests.
Only the replay checks need NetGraph. Sim itself answers time questions
without it.
