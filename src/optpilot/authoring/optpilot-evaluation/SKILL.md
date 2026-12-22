---
name: optpilot-evaluation
description: Build environments with versioned interfaces. Define tasks and evaluate solutions when requested.
---

# Work in one versioned experiment

Use only definition-v1. If Desktop supplies workspace modeling tools, use inspect and prepare for the active workspace. Write one workbench.json with optpilot metadata, check the declared files, run a live trial when controls are requested, and commit the checked version. Follow the verified SDK guide and the current tool instructions. The host selects the runtime and ledger. Report model checks, service and control evidence separately. The CLI instructions below apply only to standalone operation.

In CLI mode Desktop supplies the absolute application CLI and project ledger. In the shell, quote "$OPTPILOT_CLI" and "$OPTPILOT_EXPERIMENT_STORE". If a shell omits those variables, use the absolute paths from the session. Keep the same ledger across working folders. Never write a legacy experiment manifest, edit the ledger directly, or use an independent Task as a starting point.

## Decide where to stop

- A request to model, build a simulation, visualize, replay or reproduce a system authorizes an **EnvironmentInterface** and an **Environment** implementing it. Test the model and its viewer. Stop after verifying these two definitions. A trajectory or control for the viewer belongs to the model. It does not require a Task, instance, suite, candidate, generator or evaluation.
- If the goal is unclear, show what works and ask which decision and outcome matter. Ideas can be discussed in chat. Do not turn a suggestion into a saved task. Never infer an optimization objective from a file, a template or a demonstration.
- Only define a **Task** once the user has specified an optimization or comparison objective. Use the decision, constraints and metrics already given. Clarify material ambiguities. Keep further authoring and execution within the requested scope.

## Build and register the model

Use the injected SimCraft instructions when available. Keep an independently runnable model. Declare INTERFACE, INITIAL_SCHEMA, BINDING, build(initial=None, *, external=False) and finish(runtime). A passive world can have empty operations, declared measurement events, BINDING.operations = [] and no gateway. Do not invent controls. For standalone static previews, make the GUI open from the actual relative HTML entry in the root workbench.json "view" field. Test the entry, data and assets locally. For live sessions, follow the supplied interface publication tool instructions.

For a trusted SimCraft project in standalone CLI mode, run the following from its root. Choose a stable project name. Include every additional required source, input and viewer asset via repeated --file, using real relative file paths. workbench.json and the entry module are automatic. Omit the viewer argument for a headless model. Never freeze secrets, credentials, generated caches or the ledger.

```sh
"$OPTPILOT_CLI" simcraft register --project . --name "Scene" --store "$OPTPILOT_EXPERIMENT_STORE" --file view/index.html
"$OPTPILOT_CLI" definition graph --store "$OPTPILOT_EXPERIMENT_STORE"
```

Check the returned interface and environment refs. Inspect each with definition show REF --store STORE. The Environment must depend on exactly the saved interface version. Follow next_cursor with --cursor when needed. Registration probes trusted model code. If unavailable or unsuccessful, fix the registration or report the blocker. Do not simulate success with a screenshot or a different storage format.

For other systems, save the EnvironmentInterface first, describing the public operations, call modes and event schemas. Then save the Environment with spec.environment_interface set to that returned ref, and a frozen implementation. It may create a simulation or connect to a real system. Use mode connect for an existing system. Registration does not authorize operating real equipment. A preview is a way to inspect an implementation and never a definition of its own.

## Author additional definitions

Inspect the current schema and stored versions before writing. Use UTF-8 JSON under definitions/ with "$schema" set to "https://optpilot.io/schemas/definition-v1.schema.json", "kind" and "spec". Use the schema command for the exact required fields and the common schema for shared types. Freeze required input files or isolated program directories and use the returned resource references.

```sh
"$OPTPILOT_CLI" definition capabilities
"$OPTPILOT_CLI" definition schema
"$OPTPILOT_CLI" definition schema --name common
"$OPTPILOT_CLI" definition validate definitions/task.json --json --store "$OPTPILOT_EXPERIMENT_STORE"
"$OPTPILOT_CLI" definition save definitions/task.json --id dispatch --name "Dispatch" --store "$OPTPILOT_EXPERIMENT_STORE"
```

The last two commands illustrate a user-requested Task only. Use stable artifact IDs. To revise a definition, include --base REF and --summary with the change. Use the returned fixed version IDs, never guessed IDs, names, paths or a mutable latest version.

- An Environment and a Task each refer to an EnvironmentInterface. Task.spec.environment_interface must be a saved interface ref. Select available operations with compatible call modes and events. Define parameters, decisions, context and score explicitly. If a necessary operation is missing, extend the model and register a new pair first. Earlier tasks stay pinned.
- TaskInstance fixes inputs for a Task. TaskSuite groups instances. Candidate and CandidateGenerator declare their actual task dependencies. An Evaluation selects the environment, cases and participants. Verify the exact interface match before proposing a run.
- RuntimeSettings are launch configuration. Use the app's Evaluation setup for preflight and execution. Check the installed CLI's evaluation --help before using a command. Report measurements only from completed runs, with failures, units and coverage. Never claim an experiment ran from registration or validation alone.

Finish by telling the user what was built, the checks that ran and how to open it. For a registered graphical model, direct the user to the Environment in the project graph or the simulation tab. Use real project-relative file links.
