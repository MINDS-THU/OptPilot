# OptPilot Core

OptPilot Core is an open-source Python library and CLI for optimizing decisions in complex systems. Use it to describe a decision, connect an environment and measure how a proposed change behaves under defined conditions.

A change to an agent workflow can shift load between tools. A change to factory dispatch can increase competition for transport and buffers. A project can evaluate a single decision or several that interact across system design, operations and execution. The author supplies the environment, test cases and success criteria.

## Start with your project

| Goal | Where to start |
| --- | --- |
| Open a project and inspect its definitions and results | [Desktop first run](https://minds-thu.github.io/OptPilot/docs/demo) |
| Run a comparison from the command line | [Agent tool workflow](agent-tool-workflow.md) |
| Define a new decision and its environment | [Definition contracts](definition-contracts.md#starting-a-project) |
| Connect a simulator that requests decisions during a run | [Interactive evaluation](https://minds-thu.github.io/OptPilot/docs/interactive-evaluation) |
| Choose a supported execution path | [Runner capabilities](capabilities.md) |

## From system to evidence

1. **Define the boundary.** An Environment Interface declares the operations and events the system exposes. An Environment supplies an implementation. A Task states the decisions to make and how an outcome is assessed.
2. **Specify what runs.** A Task Instance supplies case inputs. A Candidate fills the decisions with values or programs. An Evaluation selects fixed versions and a procedure to execute them.
3. **Inspect the change.** The ledger links scores and measurements to their inputs and versions. Check constraints and per-case evidence before selecting the next change.

The [definition contracts](definition-contracts.md) cover the Desktop project model and its execution API. Core also supports [manifest-based studies](concepts.md) for scripted batch comparisons. [Install Core 0.3.0](installation.md) to use the library or CLI.
