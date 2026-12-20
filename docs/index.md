# OptPilot Core

OptPilot Core is the open-source Python library and command-line interface for defining and evaluating decisions in complex systems.

This reference covers **Core 0.3.0**. Start with the [installation guide](installation.md) to check the version and find the example scripts.

## Define what you want to change

1. Choose a decision boundary. Identify the available operations and observations, the actions a Candidate may choose and the outcomes you care about.
2. Set the case inputs and what stays fixed. Compare on shared conditions to study one change, or evaluate a combination when interacting decisions need to be assessed together.
3. Connect the change to a measurement. A saved result carries the versions and evidence for review after the project evolves.

Read [how to model decisions](concepts.md) for the vocabulary and [Definition v1 contracts](definition-contracts.md) for the precise formats.

## Choose a workflow

Use **Definition v1** to connect versioned objects in a project graph. An Evaluation specifies what to run. A run records what actually happened. Use a **manifest-based Study** to script a comparison, run Harbor or import external results. A Study review fixes the inputs before execution or import. The two workflows keep separate run records.

| Goal | Where to start |
| --- | --- |
| Inspect an existing project, report and replay | [Desktop first run](https://minds-thu.github.io/OptPilot/docs/demo) |
| Define a project and compare two dispatch rules locally | [Wafer Fab in Python](https://minds-thu.github.io/OptPilot/docs/start/#run-a-comparison-with-core) |
| Run a local Python comparison using a native Study | [Reporting-agent workflow](agent-tool-workflow.md#run-the-native-study) |
| Run a versioned Evaluation using a reviewed provider | [Start an evaluation](getting-started.md) |
| Connect an environment that requests decisions while it runs | [Interactive simulation guide](https://minds-thu.github.io/OptPilot/docs/interactive-evaluation) |

[Install OptPilot](installation.md) · [Explore measured examples](https://minds-thu.github.io/OptPilot/docs/scenes/) · [Read evidence behind a score](evidence.md)
