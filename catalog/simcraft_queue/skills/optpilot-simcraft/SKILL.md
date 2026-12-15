---
name: optpilot-simcraft
description: Prepare, review, run, or troubleshoot an OptPilot simulation Evaluation built on SimCraft. Use for batch simulation results, callback decisions and events, or shared connection checks in a project with an OptPilot checkout.
---

# Author a SimCraft Evaluation

Work from the OptPilot checkout and use the user's generated project as the output directory. Follow the setup and commands in `catalog/simcraft_queue/README.md`. The catalog is a working reference for the fixed four-tick queue. Use its source to adapt the model and definitions when the project describes a different simulation.

## Prepare a fixed case

1. Identify the workload, controllable decisions, observable events, and measurements the user wants. Put dynamics in the SimCraft model. Keep public operations and event schemas in the model’s INTERFACE, with execution settings in BINDING. Use the same DecisionGateway for the standalone policy and external control. Reuse the model declarations in the Callback Adapter. Put the measured objective, decision scope, observation projection, and Stop policy in the Task. Bind concrete inputs in a TaskInstance and choose a reproducible baseline Candidate. Changing only the score or the observations can reuse the same fixed Environment if its interface and behavior are sufficient.
2. Verify the SDK in the exact Python interpreter that will run the simulation. The reference expects the PyPI pre-release `simcraft-worlds==0.2.0a1`, imported as `simcraft_worlds`. Install the wheel following the catalog README. Compare the wheel SHA-256 with `provenance.json`. The worker's `--capabilities` checks the installed package bytes. Use `scaffold DIRECTORY` for the batch model and `scaffold DIRECTORY --interactive` to include the Callback bridge, Procedure, and Candidate. Generate into an empty directory.
3. Run the standalone model before starting an Evaluation. Compare deterministic business outputs with independently calculated expectations for the selected inputs. Keep exact versions and execution settings for meaningful comparisons. For adapted definitions, use `optpilot definition validate FILE --store STORE --json` to check the declaration and its fixed references. Use the fixed definition envelopes in `docs/definition-contracts.md` for the available schema and `docs/local-evaluation.md` for runtime scope.

## Choose the reference command

Run `catalog/simcraft_queue/run.py` from the checkout. The README supplies the interpreter, `PYTHONPATH`, and image setup for each command.

| Goal | Command arguments | Evidence |
| --- | --- | --- |
| Compare headless fixed interventions in the batch Evaluation | `run DIRECTORY --image IMAGE_ID` | One Environment version, two Task reports, call results and measured scores. The local image contains the pinned SimCraft SDK. |
| Freeze the interactive Environment and inspect the Callback host configuration | `register-interactive DIRECTORY` | Fixed EnvironmentInterface, Environment and Callback resolution for the selected host interpreter. |
| Review the fixed create-mode interactive Evaluation | `run-interactive DIRECTORY --image IMAGE_ID --review-only` | Definition references and deployment review in `interactive-registration.json` and `interactive-deployment.json`. Inspect validation, supported scope and provider readiness. |
| Execute the reviewed interactive Evaluation | `run-interactive DIRECTORY --image IMAGE_ID` | The trusted host runs the Callback Adapter and Procedure. The selected local Linux Docker image runs Candidate and Functions with Python. Use the exact reviewed directory, interpreter and image when execution is authorized. |
| Check the saved interactive result against the fixed expected trace | `verify-interactive DIRECTORY` | Reads the sealed run and compares original requests, calls, tick events, Stop, and score. Expects `[1, 2, 1, 2]`, ticks 1–4, and `{completed: 6, backlog: 0, waiting: 10}`. |
| Check two connections to one SimCraft model | `verify-shared DIRECTORY` | Runs the real Callback host on POSIX and verifies shared event sources, control handoff, peer disconnect, and creator termination. The check saves its own receipts and protocol report. |

Use the report from the requested check. `verify-shared` exercises the Adapter protocol. The full catalog Evaluation and its exact system-clock Stop use one independent create connection. For a shared Evaluation design, review the connection and scheduling scope in the local deployment documentation before choosing a supported runner.

## Diagnose and resume

| Symptom | First check |
| --- | --- |
| The SDK check fails | Run `simulation/worker.py --capabilities` with the actual simulation interpreter. Compare the pinned revision, package digest, and import location. In batch mode check the image's installation as well. |
| Deployment reports an error | Read the first error under `validation`, `support`, or `readiness`. Check the definition and fixed refs for validation failures, the profile and Environment mode for support failures, and the original interpreter, Docker executable, local daemon, and immutable image for readiness failures. |
| Simulation time stalls | Check the outstanding `choose_capacity` request and the current Candidate control or reply handle. Confirm that the original request received its reply and that the corresponding advance and poll were acknowledged. |
| A controller is interrupted or a result is incomplete | Inspect the saved run and provider evidence. Resume the original prepared run with the same project, interpreter, image, and source. Review changed inputs in a fresh project for a new run. Use the recorded measurement and report revision to distinguish an accepted call, a completed measurement, and a sealed score. |

Treat the original ledger and provider receipts as evidence. Make fixes in author files and validate them before a new launch. Keep author tools, the ledger, and private inputs outside Candidate code. Let Core pass only the observations and controls declared for that Candidate.
