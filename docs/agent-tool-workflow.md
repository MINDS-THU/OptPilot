# Tool orchestration for a reporting agent

A reporting workflow can resolve an account and query its usage as separate tool calls, or combine both operations in one service. That choice changes which worker pools jobs use. When requests overlap, admission order and retry behavior determine how work moves through those pools.

This example uses real, read-only SQLite queries over synthetic usage records. Request arrivals, deadlines, capacity and service ticks are specified in the cases. The comparison measures results under those model conditions. It runs without an LLM account or a remote service.

| Decision | What the project varies | Evidence |
| --- | --- | --- |
| Workflow design | Separate account resolution and aggregation or one combined tool | Tool calls and pool usage for each request |
| Operations | Admit by arrival time or by earliest deadline | Start and completion tick, deadline met |
| Execution | Allow no retries or one retry for transient errors | Failed attempts, retries and verified results |

## Run the native Study

From the Core source checkout, use a new output directory.

```sh
uv run python catalog/agent_tool_workflow/run.py ./reporting-workflow-results
```

Open `report.html` for the comparisons. Use `run.json` to inspect tool calls and `review.json` to identify the frozen case, grader and Candidate versions. The current workload shows how fewer tool calls can coexist with more missed deadlines when combined requests compete for one worker pool. Check the inputs and per-request records before transferring that observation to another service.

[Source, workload and verification details](https://github.com/MINDS-THU/OptPilot/tree/main/catalog/agent_tool_workflow/)

## Inspect the definitions in Desktop

Run the catalog's [registration command](https://github.com/MINDS-THU/OptPilot/tree/main/catalog/agent_tool_workflow/#run-the-same-workload-as-a-definition-v1-evaluation) with `--register-only` and the immutable ID of the Python image you plan to use. Docker can stay offline during registration. Open the generated folder with **Open project**. The relationship graph connects the Task, three Task Instances and five Candidates to the Evaluation. **Expand all** shows the versions inside the folded groups.

Registration writes definitions and version references. The native results remain in the Study output directory.

## Run the managed Evaluation and verify the saved report

The Definition v1 Evaluation assigns each of the five Candidates to all three Task Instances. Each measurement records one workload operation. The Score uses its recorded result. The managed run was verified end to end across all 15 assignments. Its scores and per-request tool evidence matched the separately executed native Study. Deadlines, capacity and service times describe the synthetic workload model. The reported ticks measure time in that model.

Run from the Core source checkout on a trusted POSIX host with a local Linux Docker daemon. Replace `LOCAL_PYTHON_IMAGE` with the name of a trusted local Linux Python 3.10+ image with SQLite support. A Python slim image is a suitable starting point. Use a new project directory. The command checks provider readiness before starting the Evaluation. The `--execute` flag authorizes the checked-in Adapter and Procedure to run under your local account. The workload and scoring functions run in Docker.

```sh
image=$(docker image inspect --format '{{.Id}}' LOCAL_PYTHON_IMAGE)
uv run python catalog/agent_tool_workflow/run_definition.py \
  ./reporting-workflow-project --image "$image" --execute
```

Open the generated folder in Desktop to explore the graph and review the saved run in **Runs and results**. In the folder, `versions.json` pins the inputs and `evaluation-report.json` contains the sealed report plus an audit of each measurement, call, score and tool-attempt history.

To verify a finished run from disk, use the same catalog source and point the verifier at the existing project. It checks all 15 saved measurement, call and score links against the expected workload results and regenerates `evaluation-report.json`. This command needs no Docker connection and does not start another Evaluation.

```sh
uv run python catalog/agent_tool_workflow/run_definition.py \
  ./reporting-workflow-project --verify-only
```

Success prints `"verified": 15` and the path to the regenerated report. An unsealed run fails verification.

[Local Evaluation deployment API](local-evaluation.md) covers provider review, execution and recovery.
