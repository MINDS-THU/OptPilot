# OptPilot Core

OptPilot Core is the open-source Python library and command-line interface for defining and evaluating decisions in complex systems.

A reporting workflow determines which worker pools requests depend on. Its scheduling policy determines who gets capacity, and retries consume capacity that other requests may need. Similar dependencies occur when equipment layout affects a robot's actions, or when network topology changes how traffic can be scheduled. OptPilot records the decisions under study, the conditions in which they run and the evidence used to score them.

## Define what you want to change

1. Choose a decision boundary. Identify the available operations and observations, the actions a Candidate may choose and the outcomes you care about.
2. Set the case inputs and what stays fixed. Compare on shared conditions to study one change, or evaluate a combination when interacting decisions need to be assessed together.
3. Connect the change to a measurement. A saved result carries the versions and evidence for review after the project evolves.

Read [how to model decisions](concepts.md) for the vocabulary and [Definition v1 contracts](definition-contracts.md) for the precise formats.

## Start with a suitable execution path

| Goal | Where to start |
| --- | --- |
| Inspect an existing project, report and replay | [Desktop first run](https://minds-thu.github.io/OptPilot/docs/demo) |
| Run a local Python comparison using a native Study | [Reporting-agent workflow](agent-tool-workflow.md#run-the-native-study) |
| Run a versioned Evaluation using a reviewed provider | [Start an evaluation](getting-started.md) |
| Connect an environment that requests decisions while it runs | [Interactive simulation guide](https://minds-thu.github.io/OptPilot/docs/interactive-evaluation) |

[Install OptPilot](installation.md) · [Explore measured examples](https://minds-thu.github.io/OptPilot/docs/scenes/) · [Read evidence behind a score](evidence.md)
