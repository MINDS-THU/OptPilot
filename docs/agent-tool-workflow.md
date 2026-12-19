# Tool orchestration for a reporting agent

A reporting workflow can resolve an account and query its usage as separate tool calls, or combine both operations in one service. That choice changes which worker pools jobs use. When requests overlap, admission order and retry behavior determine how work moves through those pools.

This example uses real, read-only SQLite queries over synthetic usage records. Request arrivals, deadlines, capacity and service ticks are specified in the cases. The comparison measures results under those model conditions. It runs without an LLM account or a remote service.

| Decision | What the project varies | Evidence |
| --- | --- | --- |
| Workflow design | Separate account resolution and aggregation or one combined tool | Tool calls and pool usage for each request |
| Operations | Admit by arrival time or by earliest deadline | Start and completion tick, deadline met |
| Execution | Allow no retries or one retry for transient errors | Failed attempts, retries and verified results |

## Run the example

From the Core source checkout, use a new output directory.

```sh
uv run python catalog/agent_tool_workflow/run.py ./reporting-workflow-results
```

Open `report.html` for the comparisons. Use `run.json` to inspect tool calls and `review.json` to identify the frozen case, grader and Candidate versions. The current workload shows how fewer tool calls can coexist with more missed deadlines when combined requests compete for one worker pool. Check the inputs and per-request records before transferring that observation to another service.

[Source, workload and verification details](https://github.com/MINDS-THU/OptPilot/tree/main/catalog/agent_tool_workflow/)
