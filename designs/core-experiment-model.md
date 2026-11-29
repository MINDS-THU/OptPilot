# OptPilot Core experiment model

The experiment manifest separates a test from the solutions it evaluates. A Task
defines the decision contract and measurements. An Instance provides one case,
and a Suite groups Instances. A Candidate is a proposed solution. A Study
selects candidates, cases and execution settings. Review saves the resolved
input versions, and each Run records what happened when that review was
executed. [The experiment model](../docs/concepts.md)

## Implementation

| Responsibility | Implementation |
| --- | --- |
| Public commands and Python API | [experiment_cli.py](../src/optpilot/experiment_cli.py) and [experiment.py](../src/optpilot/experiment.py) |
| Manifest validation and saved artifact versions | [Experiment schema](../src/optpilot/schemas/experiment.schema.json) and [_experiment_catalog.py](../src/optpilot/_experiment_catalog.py) |
| Study selection and compatibility checks | [_experiment_study.py](../src/optpilot/_experiment_study.py) |
| Native execution and generation | [_experiment_execution.py](../src/optpilot/_experiment_execution.py) |
| Versions, results and evidence | [_experiment_store.py](../src/optpilot/_experiment_store.py) |
| Resource planning and shared supply | [experiment_resource_plan.py](../src/optpilot/experiment_resource_plan.py) and [experiment_resources.py](../src/optpilot/experiment_resources.py) |
| Managed Harbor jobs and receipts | [harbor_runner.py](../src/optpilot/harbor_runner.py) |

A Run has separate Trial and Attempt records. A Trial identifies a Candidate,
an Instance and a repetition. Attempts capture retries or failures at that
comparison point. A repeated run gets a new identity even when it uses the
same review. [Run lifecycle](../docs/how-it-works.md) · [Results and evidence](../docs/evidence.md)

Native graders can evaluate parameters or programs and provide permitted
feedback to a Generator. Harbor executes fixed agent configurations and owns
its job lifecycle. Manual tasks obtain measurements through work orders.
[Execution options](../docs/capabilities.md) · [Generator protocol](../docs/methods.md)

A resource is a registered supply that experiment activities can reserve or
consume. The manifest declares claims and reviewed budgets. The registry tracks
current availability, reservations and usage receipts. [Resource operations](../docs/operations.md)
