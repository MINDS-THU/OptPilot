# Model a decision

A system's structure shapes which actions are possible. Operational policies allocate shared resources. Execution changes the state available to later decisions. Model the boundary around the change you want to study, then decide when the evaluation should measure its effects.

## What stays fixed?

Choose the conditions that are common to the comparison. In the reporting workflow, request arrivals and deadlines are case inputs. The worker-pool limits describe the available resources. The Candidate can select tool structure, admission and retry behavior. If one change alters the options of another decision, make that dependency explicit and evaluate the combination. Use separate comparisons to estimate the role of individual changes when feasible.

An **Environment Interface** declares the operations and events at the decision boundary. An **Environment** implements a fixed version of that interface. A **Task** specifies the decisions available to a Candidate, their scope and the functions that measure performance. A **Task Instance** supplies one case with concrete inputs and background conditions. A **Task Suite** collects cases.

A **Candidate** supplies values or programs for a specific Task version. For example, it might supply a design parameter or a policy that reacts to events. The project author supplies the executable Environment, the cases and the criteria for the result.

## What did we choose, and what actually ran?

A definition-v1 **Evaluation** selects fixed versions of its inputs and defines assignments, procedures and reporting. A saved run has its own execution history, measurements and report revisions. A score can reference more than one measurement. Follow its measurement IDs to see which Candidates, Instances and Environments were used and what evidence was recorded.

A definition's artifact ID identifies it across revisions. The version reference identifies the exact saved document and its declared dependencies. A new revision does not overwrite earlier reports.

## How the Python Study path records evidence

A manifest-based **Study** describes a scripted comparison. A **review** resolves its cases and Candidates to exact versions. A **Run** executes that review. A **Trial** measures one Candidate on one case for one repetition. An **Attempt** records an execution or a retry of that Trial. This workflow has its own run and evidence records.

The [reporting-agent example](agent-tool-workflow.md) provides runnable entry points for both the native Study and a managed Definition v1 Evaluation. See [reading evidence](evidence.md) for the chain from a saved score to what ran.
