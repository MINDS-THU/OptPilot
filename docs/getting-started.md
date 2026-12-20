# Start an evaluation

First identify what a Candidate can change. Choose a case with explicit inputs and a measurable outcome. A case is useful when you can explain what stayed fixed across the candidates and what they were allowed to do. Start with a single decision or a combination with a clear reason to evaluate together.

## Inspect a saved Evaluation

In a [Desktop project](https://minds-thu.github.io/OptPilot/docs/scenes/), open a Task and review its decisions, objectives and constraints. Follow its linked Evaluation to a specific run and report revision. A completed score points to its measurement, the Candidate and Instance, and the versioned Environment used by the run. A simulation capture may include a 3D replay.

Browsing saved reports needs no assistant account. The [Desktop guide](https://minds-thu.github.io/OptPilot/docs/demo) explains installation and the requirements for starting a new run.

## Run a local comparison

The [reporting-agent workflow](agent-tool-workflow.md#run-the-native-study) uses the Python Study path to compare five configurations across three fixed workloads. Tool calls use read-only SQLite with synthetic inputs and modeled timing. Run the Study from the [Core source checkout](installation.md#core-from-source) without a model account or Docker.

Open the HTML summary and check an individual trial in the saved run. The review identifies the exact case, grader and Candidate versions used by the trial.

## Define and run a managed Evaluation

[Model the decision](concepts.md) and register fixed [Definition v1 contracts](definition-contracts.md#starting-a-project). Attach the cases and Candidates to an Evaluation and choose a supported Environment and procedure. Review the provider requirements and the proposed execution before starting a run. The [local deployment guide](local-evaluation.md) covers preflight, approval and execution.

The [reporting-agent workflow](agent-tool-workflow.md#run-the-managed-evaluation-and-verify-the-saved-report) also has a managed Evaluation on a supported POSIX host with Docker. The [interactive evaluation guide](https://minds-thu.github.io/OptPilot/docs/interactive-evaluation) covers a simulator that requests decisions during a run. These two examples exercise different execution paths with the same vocabulary for cases, decisions and evidence.
