# Reading the evidence behind a score

Start with the record that produced the number. The project's definitions
tell you what could run. The report identifies the cases that actually ran,
the measurements used by each score and the versions that produced those
measurements.

| Starting point | Follow the score through | Evidence you can inspect |
| --- | --- | --- |
| Desktop Evaluation node | Fixed Evaluation → run and report revision → score row → measurement | Task Instance, Candidate, Environment, recorded events and 3D frames when captured |
| Python Study | Reviewed Study → Run → Trial at one instance, Candidate and repetition | Exact input versions, score and the recorded attempts and grader outputs |
| Managed reporting-agent Evaluation | Report row → score → measurement → recorded operation | The request workload and tool configuration, independently checked values and per-request attempt history |

For a software example, the [managed reporting-agent report](agent-tool-workflow.md#run-the-managed-evaluation-and-verify-the-saved-report) records 15 measurements across five Candidates and three fixed workloads.

## Trace a Desktop score to a measurement

Open **Automated Chemistry Lab** in **Project library**. In **Project
structure → Relationship graph**, find **缩短接收座移位后的调试时间** (shorten
commissioning after moving the receiving fixture). Open its linked
Evaluations. The graph shows the intended assignments. The report identifies
the cases and Candidates that the selected run actually measured.

The two saved runs use the same Environment, Task Instance, seed and
equipment reservation. The fixture-only run did not qualify the change.
The run that evaluated four variants selected a combined change to the
fixture and trajectory, then passed a separate simulation check. It covered
both classes of demand, up from one for the fixture-only run. Recorded
development time rose from 56.14 to 254.87 simulated seconds.

Beside **Replay in 3D**, open **Choose and compare** and use **Add comparison**
to select the other measurement. **Compare in 3D** opens them side by side. Use
**First difference** to find where the Candidates made different decisions
with the same observation. The recorded qualification outcome and the
development time refer to this simulated workload, including its reservation
and equipment assumptions.

![Desktop paired replay showing the fixture-only change failing the contact check and the joint adjustment passing holdout verification](assets/lab-paired-qualification.webp)

The paired replay is paused at the qualification event for both measurements.

### Read the saved report and events in Python

With Core 0.3.0, run this from an editable copy of the lab project. It follows
one saved report score to the corresponding event.

```python
from pathlib import Path

from optpilot.evaluation_queries import evaluation_report
from optpilot.evaluation_simulation import evaluation_measurement_playback

store = Path(".optpilot/experiments")
version = "v-1c81cd0671d3975e67a2d6481f8c8cda26693af7343ca524b151c978856619e8"
run = "evaluation-2a5daacb102a472781d798a97f758384"
report = evaluation_report(store, version, run, revision=5)["report"]
score = report["rows"][0]["scores"][0]
playback = evaluation_measurement_playback(
    store, version, run, revision=5, measurement_id=score["measurement_ids"][0],
)["playback"]

print(score["value"]["qualified_changes"])  # 1
event = next(record for record in playback["events"] if record["name"] == "variant_checked")
print(event["data"]["qualified"])  # True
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

A project's **Preview interface** opens its current declared view.
**Replay in 3D** opens a recorded measurement. Editing the environment or
changing the preview leaves existing reports tied to the versions they ran.

Before comparing results across experiments, check the Task, Environment,
Instance and seed. Then check the number of completed measurements and which
rows have valid scores. Missing or failed measurements require separate
inspection.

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
