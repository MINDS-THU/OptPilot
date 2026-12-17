# Two decisions in one SimCraft packing cell

The synthetic cell starts with three express and four regular orders. Each of
two waves spends 10 seconds staging one lane and 50 seconds packing orders.
The scheduler selects a lane. The staffing controller then assigns one or two
packers. Each packer completes one order per wave.

From an OptPilot source checkout, use Python 3.11+ with the optional SimCraft SDK.
The shared Callback host currently requires POSIX.

```sh
uv run --with simcraft-worlds==0.2.0a1 python catalog/simcraft_dispatch/simulation/model.py
uv run --with simcraft-worlds==0.2.0a1 python -m catalog.simcraft_dispatch.run
```

The first command works with SimCraft alone. The second creates a temporary Core
store, registers an immutable Environment, and exercises two connections to the
same system. The scheduler and staffing controller alternate. Both receive the
same four events at 10, 60, 70 and 120 seconds. The provider rejects a revoked
reply and recovers the pending request at 60 seconds after a process restart.
The default policies leave three orders. One packer per wave would leave five.

## Adapt another trusted project

Use the same interpreter as the SDK. From the checkout, try the following
in a Python session.

```python
from optpilot.simcraft import load_project, register_project, run

project = "catalog/simcraft_dispatch/simulation"
with load_project(project) as model:
    policies = {**model.POLICIES, "assign_packers": lambda ready: 1}
    print(run(model, model.INITIAL, policies)["metrics"])
registration = register_project(project, "packing-store", name="packing")
print(registration["environment"], registration["interface"])
```

Both APIs execute trusted Python. Review project files and dependencies first.
The loader uses the SimCraft 0.2.0a1 project import scope. Keep lazy imports and
simulation runs inside the context. The registration includes the manifest,
the entrypoint and package initializers. List extra project-relative helpers or
data explicitly, for example `files=["routes.py", "data/orders.json"]`. Files
must be regular, non-hidden and inside the project. Use paths relative to
`__file__` in model code. Checkpoints, caches and the working directory are
excluded by default. Runtime resolution records the interpreter, frozen Core
and installed SDK content. A changed SDK requires a new registration.

Use the returned fixed interface for Tasks, and the Environment in an
interaction Evaluation. Bind agent permissions, measurements and scoring in
Core. The small executable above exercises the Adapter protocol directly,
without creating an Evaluation or granting its receipt journal to Candidates.
The shared Evaluation test in `tests/core/test_simcraft_shared_evaluation.py`
covers reuse of an existing Task, two separate measurement intervals and
recovery of a lost reply.

## Contract

* `workbench.json` points to `model:build`. The model also exports
  `INITIAL_SCHEMA`, `INTERFACE`, `BINDING` and `finish(runtime)`.
* SimCraft 0.2.0a1 allows one external gateway per Coordinator. Use
  `BINDING.operations` only for sequential choices at that gateway. The
  request's `context.operation` selects the matching policy. Each policy
  receives only the declared observation. The accepted action is the immediate
  result. Concurrent independent gateways and proactive calls are unsupported.
* Declare a separate schema for every event. With `BINDING.operations`, each
  completed event is `{"event": name, "data": value}`. The original
  `BINDING.operation` profile still accepts one callable and bare event data.
* Add `BINDING.event_sources` to stream public events at their SimCraft
  publication times. Map each event to one distinct `session.port` event
  output. The complete ordered stream must match `finish(runtime)["events"]`.
  Without this mapping the provider publishes the final report at the horizon.
* Models must be deterministic for fixed initialization and decisions, with
  no external effects. State recovery replays committed transitions and
  compares public request and event digests. SimCraft's transient request IDs
  stay inside the provider. No model callbacks are delivered twice on replay.
  Long histories increase journal and replay costs. Use the in-process runner
  for isolated high-volume policy comparisons.

## Run an independent simulation service

From the checkout on POSIX, run the following self-contained acceptance example.

```sh
uv run --with simcraft-worlds==0.2.0a1 python -m catalog.simcraft_dispatch.factory
```

The example starts an independent factory process in a private temporary
directory and uses a local relay to create four cells. It deliberately drops
the relay after one advance, then restarts the whole factory during another
unconfirmed advance. The original request IDs recover both results. A second
connection takes over the first cell at 60 seconds. The four independent
clocks finish at 120, 10, 60 and 70 seconds. A new run starts with a new
system ID and a zero clock. The example terminates only its own processes.

For a persistent setup, prepare one new private directory and save the
registration outside the simulation's source tree. Use a short local path
to stay within the Unix socket path limit.

```python
from pathlib import Path
import json
from optpilot.simcraft_service import register_service

registration = register_service(
    "catalog/simcraft_dispatch/simulation", "packing-store", "packing-factory"
)
Path("factory-registration.json").write_text(json.dumps(registration))
print(registration["service_command"])
```

Start the printed argument list as a separate process. It runs the frozen
Python sources, verifies the SDK and prints `ready` after binding the local
socket. Keep the returned registration, interpreter, source directory and
provider journals together. Keep this deployment private to its owner.
The service operates on deterministic simulations under one trusted OS user.
It exposes no TCP listener, hardware control, or account authentication.

1. Use the returned `environment` as the create Environment in a Core
   interaction Evaluation. Supply the registered initialization schema and
   subscribe to the model's events. The first verified host pins one
   coordinator and deployment. The factory owns the Callback Adapter,
   durable decisions, system clock and receipt journal.
2. For another Evaluation, call
   `connect_environment(store, registration["environment"], system_id)`
   from `optpilot.simcraft_service` and use that Environment with the original
   runner's `shared_host`. Use the same store, event selection and active
   deployment. Supply `initial=None`. Core verifies the original create
   receipt before admitting the connection. Each connection has its own
   sender, request IDs and control revisions.
3. Revoke control before handoff. Disconnect a peer separately. Only the
   creator can terminate a system, after peers disconnect. Reset by opening
   a new system with a fresh request ID. Retrying the old open recovers the
   original result. Reconnecting to a system preserves its clock.
4. On relay loss, reconnect the same fixed host and reconcile outstanding
   operations using their original IDs. On service loss, restart the original
   `service_command` before reconnecting. Missing journal files block recovery.
   Closing the relay leaves the factory running. Send SIGTERM to the factory
   after its work is complete.

This service supports one attached Core relay at a time, with multiple
logical connections on its shared transport. It requires the original
create receipt in the same Core store. It does not adopt arbitrary running
systems by ID. The clock advances only through explicit simulation calls.
The shared Evaluation test uses Core for measurement boundaries and scores,
with local test implementations of the Candidate and Function backends.

To run the optional integration tests, install the SimCraft SDK and Core
dependencies in one interpreter, then from this checkout use the following.

```sh
export OPTPILOT_TEST_SIMCRAFT_PYTHON=/absolute/path/to/venv/bin/python
export OPTPILOT_TEST_SIMCRAFT_SERVICE=1
uv run python -m unittest discover -s tests/core -p 'test_simcraft*.py'
```
