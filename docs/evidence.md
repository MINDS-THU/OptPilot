# Reading the evidence behind a score

Start with the record that produced the number. The built-in Desktop projects
use definition-v1 Evaluations. The public headless dispatch study uses a
manifest-based Study. They have separate inputs, run records and outputs.

| Starting point | Follow the score through | Evidence you can inspect |
| --- | --- | --- |
| Desktop Evaluation node | Fixed Evaluation → run and report revision → score row → measurement | Task Instance, Candidate, Environment, recorded events and 3D frames when captured |
| Public headless dispatch study | Reviewed Study → Run → Trial at one instance, Candidate and repetition | Recorded seed, exact input versions, score, episode metrics and action counts |

## Trace a Desktop score to a measurement

In the 0.3.0 candidate, open **Three-floor Machining & Assembly Plant** from
**Project library**. In **Project structure**, choose **Relationship graph** and
open the Evaluation under the task **增加准时发运的批次** (increase on-time
shipments). The bundled task and its Evaluation names are in Chinese.
The graph shows what the
Evaluation declares. The report, including its run and revision, shows what
was measured. A linked Candidate may appear in a definition even when a run
never measured it.

The two saved plant evaluations use the same Task Instance, Environment v1,
seed 42 and 3,600-second horizon. Both start independently with faults enabled.
The Task measures on-time shipments and requires at least 12 shipped lots.
It records the constraint as `shipped_residual = 12 - shipped`. A residual of
zero or less meets the minimum.

| Candidate | Shipped | On time | Late | Meets shipment minimum |
| --- | ---: | ---: | ---: | --- |
| Balanced dispatch and lift scheduling | 22 | 16 | 6 | Yes |
| Urgency-first dispatch | 21 | 11 | 10 | Yes |

Open **Choose and compare** from the report. Select the saved measurement,
then use **Add comparison** to select the other Candidate's compatible
measurement. **Compare in 3D** puts the two measurements side by side. At
0 simulated seconds, both controllers see nine queued jobs and reply to
`dispatch_fleet` with `balanced` and `urgency`. At 300 seconds they answer
`sequence_lifts` with `balanced` and `oldest`. Each measurement has six
decisions of each type and one `finished` event. The score uses the counters
in that final event. The 3D viewer gets positions from the model frames
captured for the same measurement.

The balanced configuration shipped five more lots on time in this case.
The two configurations change dispatch and lift scheduling together, so
this comparison cannot isolate the effect of either change. The public
headless comparison uses a separate model and measures individual
vehicle assignments.

### Read the saved report and events in Python

With Core 0.3.0, run this from the root of an editable copy of the bundled
plant project. The example reads the balanced run from the candidate.

```python
from pathlib import Path

from optpilot.evaluation_queries import evaluation_report
from optpilot.evaluation_simulation import evaluation_measurement_playback

store = Path(".optpilot/experiments")
version = "v-259a017cffa4688d1a9d1f30b5de7bc9056d38725c9cf233cbb34e0913410fb7"
run = "evaluation-bdcf72fb8ec04157931b1e4dbdce255f"
report = evaluation_report(store, version, run, revision=5)["report"]
score = report["rows"][0]["scores"][0]
playback = evaluation_measurement_playback(
    store, version, run, revision=5, measurement_id=score["measurement_ids"][0],
)["playback"]

print(score["value"]["on_time"])  # 16
print(playback["events"][0]["data"])  # dispatch_fleet, balanced, 0.0 s
print(playback["events"][-1]["data"]["shipped"])  # 22
```

The report's measurement ID selects the event window for the same score.
This query reads saved records without launching the simulator.

### What the playback can show

Core can read a bounded window of saved events for a completed measurement.
Some simulations also record model frames and the data behind each decision.
The 3D player uses that capture when a compatible viewer is available. It
opens a saved measurement without running a Candidate again. An event window
by itself cannot recover motion between events. See
[local Evaluation evidence and replay](local-evaluation.md#read-saved-measurement-playback).

A project's **Preview interface** opens the view currently declared by that
project. In this example it shows Environment v3 and the revised forklift
routes. **Replay in 3D** on the saved report opens the captured v1 measurement.
Editing a project's model or preview leaves the earlier report tied to the
version it ran.

Before comparing results across experiments, check the Task, Environment,
Instance and seed. Then check the number of completed measurements and which
rows have valid scores. Missing or failed measurements require separate
inspection.

## Read the public dispatch result

In the [factory dispatch case study](case-study-asteria.md), Travel first
shipped five lots on repetition 4 and met all five deadlines. Urgency first
shipped 13, nine of them on time, on the same seed. Read on-time percentage
with shipment count and ending work in progress. The saved action totals can
show how often a rule held, dispatched or sent a vehicle to charge. They do
not give the order of those actions.

## Read a manifest-based Run

Use `optpilot experiment detail RUN_ID --project PROJECT`. Supply the same `--store` used for the Run if you chose a separate ledger.

| Field | What to check |
| --- | --- |
| `reviewId`, selected version IDs | Which Study revision, Suites, Instances and Candidates were chosen? |
| `executionOrigin`, `runner`, `usedVersionIds` | Did Core manage execution or import a report? Which versions does the evidence attribute to the work? |
| `plannedTrials`, `completedTrials`, `state` | What was planned and how much work reached a terminal state? Completed Trials include failures and cancellations. |
| `trials` | Check the case, Candidate, repetition, state, metrics and available evidence. Native `attempts` show retries and errors at that same coordinate. |
| `aggregates` | Read `validTrials` alongside `totalTrials` in each Candidate–Task group. Each metric reports the mean, minimum, maximum and sample count over available successful measurements. |
| `generations` | Which scores were available when a Generator proposed a Candidate? Follow the returned version IDs back to that call. |
| `resourceUsage` | Which activities reserved supply, and which have observations or outstanding measurements? A reservation is evidence of an allocation. A usage receipt records measured consumption. |

Aggregates group recorded Trials by Candidate and Task version. A mean over two successes and one failure describes the two successes. Inspect whether the failure affected the same case for each Candidate before comparing the means. For a generator that stops before exhausting its budget, the planned count can also exceed the number of scheduled Trials.

## Inspect the versions from a manifest-based Run

`optpilot experiment graph` lists saved versions and Run summaries. In a managed Run, `usedVersionIds` reflects recorded execution. A Candidate may appear in the review and have no execution link if the Run stopped before that Candidate started.

Use `optpilot experiment version VERSION_ID` to see the definition, dependencies, source paths, sizes and SHA-256 digests. The definition omits inline private Instance values. To read a saved text file, pass its exact listed path to `optpilot experiment version-file VERSION_ID PATH`. These commands read the project ledger, so you can inspect the grader that produced an old score after editing the working copy. [CLI reference](cli.md)

## Interpret external and human evidence

A managed Harbor Run retains the runner's actual job and Trial IDs and raw verifier evidence. Harbor controls retries. A terminal Trial report alone cannot establish an Attempt history. For imports, check the source, job ID, external Trial IDs and coverage. A summary-only import can support a reported aggregate. Individual failures and input-version links require corresponding trial records and confirmed bindings. [External results](external-results.md)
