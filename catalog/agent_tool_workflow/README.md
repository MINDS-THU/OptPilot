# Tool orchestration for a reporting agent

A reporting agent might resolve an account, query its usage and return the result as separate steps. It could also call a service that resolves the account and aggregates usage in one request. That cuts calls per report, but leaves fewer ways to distribute work when requests arrive together. Admission order and the handling of failures matter even when both workflows calculate the same answer.

This case measures those choices independently where possible. It runs two read-only implementations against the same SQLite tables. The separate workflow calls account resolution and then an aggregation tool. The combined workflow executes one query. Both compute a row count and the sum of usage units for a requested date interval. The grader checks the result with a separate pass over the input records.

| Decision | Alternatives | What changes |
| --- | --- | --- |
| Workflow structure | Separate lookup and aggregation, or one combined tool | Tool dependencies and which capacity pools the request uses |
| Request admission | Arrival order or earliest deadline | Which eligible request gets the next free tool slot |
| Execution recovery | Zero or one retry | Whether an injected transient failure is retried after one tick |

The request tapes include steady arrivals, overlapping deadlines and transient tool failures. A failing attempt occupies its modeled tool slot and returns a failure before executing any SQL. Usage rows and arrivals are synthetic. The tools execute real SQL and record successful values or failures by request. Service times and limits are authored model inputs. A tick measures time in this model. A valid result is an independently verified total or a correct no-match response for an unknown account. This experiment needs Python and OptPilot Core without external services, accounts or model inference.

## Run the comparison

From a Core source checkout with dependencies installed, give the runner a new output path.

```sh
uv run python catalog/agent_tool_workflow/run.py ./reporting-workflow-results
```

The command writes the review, run, ledger and HTML and JSON comparison reports. Open `report.html` to compare the five configurations across the three workloads. Look at a trial in `run.json` to trace each tool attempt to a request, start and finish tick, result and candidate version. The saved review pins the candidate, cases, evaluator source and usage rows for that run.

## Read the trade-offs

Keep the comparisons within one workload. On the burst workload with arrival order and no retries, the separate and combined configurations deliver eight valid results each. The combined tool uses 8 attempts instead of 15, but 1 report meets its deadline instead of 5. Under these model assumptions, the single combined worker becomes the constraint.

On the failure workload, enabling one retry for the separate workflow with deadline admission increases valid results from 6 to 8 and on-time results from 4 to 6. Attempts rise from 15 to 17. The report records the failures and recovered tool calls. These are findings for the supplied request tapes, service model and capacities.

The project uses Core's manifest-based Study workflow. See the technical reference for the distinct definition-v1 Environment, Task, Candidate and Evaluation contracts used in the Desktop project workspace.

## Run the same workload as a definition-v1 Evaluation

Use a trusted POSIX host and a local Linux Docker daemon with an existing Python 3.10+ image. The image needs a `python` executable, SQLite support in Python, and the shell utilities the Core Docker provider uses. Start from a trusted Linux Python slim image. Neither the worker nor the scoring functions need a model account or an extra Python package.

```sh
image=$(docker image inspect --format '{{.Id}}' LOCAL_PYTHON_IMAGE)
uv run python catalog/agent_tool_workflow/run_definition.py ./reporting-workflow-project --image "$image" --execute
```

Replace `LOCAL_PYTHON_IMAGE` with an existing local image. Use a new project path. The command registers the definitions, checks the pinned provider and runs only after the explicit `--execute` approval. For review without execution, omit that flag and use a different fresh path if you later choose to run. The Adapter and Procedure run under your local account. The tool workload and scoring functions run in the supplied image.

To create a project for inspection while Docker is offline, use `--register-only` and supply a known immutable image ID directly. This writes the definitions and their version references without checking provider readiness or creating any Evaluation run. Open the resulting folder in Desktop to inspect the project graph. When ready to run the example, generate a fresh project with `--execute` on the host with the selected image and Docker executable.

Each Candidate binds a workflow configuration to the Task's one batch operation. The Evaluation assigns all five configurations to the same three Task Instances. The Procedure starts one reusable batch system. The Task maps each Instance's workload and each Candidate's configuration into the call arguments. Each measurement starts its own worker against a fresh copy of the read-only data. The Score reads that measurement's recorded operation result.

Open the generated project folder in Desktop to inspect the project graph and the saved Evaluation. `versions.json` lists the exact inputs. `evaluation-report.json` contains the sealed report and the verified link from each score to its measurement, operation result, and tool-attempt history. Provider settings include the local paths and image used for this run. Generate a new project for another host or image.
