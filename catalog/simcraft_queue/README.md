# SimCraft queue Evaluation

For project-scoped Codex authoring, ask Codex to read the
[`optpilot-simcraft` skill](skills/optpilot-simcraft/SKILL.md) from this checkout.
It covers preparation, review, execution, and diagnosis using the catalog commands.

Six jobs enter a queue together. The service can normally finish one job
per second. It can double capacity for two of the next four seconds.
Should it scale up immediately or wait until the last two seconds?

## Register the definitions with Core

From the repository root, run these commands with [uv](https://docs.astral.sh/uv/).
This step needs only Core. It saves definitions without installing the
SimCraft SDK, starting Docker or running the simulation.

```sh
uv run python -m catalog.simcraft_queue.define queue-definitions
uv run optpilot definition graph --store queue-definitions
```

In [define.py](define.py), `register_system` and `register_plans` use
`register_definition` to save eight versions. Each call returns a fixed
reference for the next definitions to use. The two plans share the first four.

| Definition | What the example specifies |
| --- | --- |
| Environment Interface | `choose_capacity` requests a reply of 1 or 2. Each `queue_tick` reports the number completed, the backlog and the accumulated wait. |
| Environment | A fresh simulation implements the interface. Core freezes the model, worker and adapter with `freeze_directory`. |
| Task | Choose the capacity each second. Maximize completed jobs and minimize waiting, using the last `queue_tick` for the score. |
| Task Instance | Start with six arrivals and run for four seconds. |
| Two Candidates | The same controller follows either `early` with `[2, 2, 1, 1]` or `late` with `[1, 1, 2, 2]`. |
| Two Evaluations | Each pairs one candidate with the shared environment and instance. |

For a closer look, copy the `task` reference printed by the first command
and use `uv run optpilot definition show VERSION --store queue-definitions`,
replacing `VERSION` with that reference. Try changing the `late` schedule
in `schedules()` to `[1, 2, 1, 2]` and registering again with the same
interpreter. Only the late Candidate and its Evaluation get new versions.
Restore the original schedule to reproduce the results below.

## Compare two capacity schedules

[compare.py](compare.py) uses the same definitions and schedules. It registers
them in a new output directory under `ledger/`, leaving `queue-definitions`
untouched. Each invocation needs a fresh output directory. The Evaluation
records the Python executable used to run its procedure, so changing the
interpreter path can change the Evaluation reference.

The reference pins the [SimCraft 0.2.0a1 pre-release](https://pypi.org/project/simcraft-worlds/0.2.0a1/)
and imports `simcraft_worlds`. The [provenance file](provenance.json) records
both the wheel SHA-256 and the digest of its installed package files. The
worker checks the package contents and import location before loading the SDK.
Use a fresh scaffold for this version. Older ledgers keep their original
interpreter, adapter, wheel and image identities.

Preview both schedules in Python without Docker. This writes simulated
results with `mode` set to `preview` and creates no Evaluation runs.

```sh
uv run --with simcraft-worlds==0.2.0a1 python -m catalog.simcraft_queue.compare queue-preview
uv run optpilot definition graph --store queue-preview/ledger
```

For scored Evaluations, review the trusted example code first. On a POSIX host
with a local Linux Docker engine and the Python image already installed, run

```sh
image=$(docker image inspect --format '{{.Id}}' python:3.12-slim)
uv run --with simcraft-worlds==0.2.0a1 python -m catalog.simcraft_queue.compare queue-results --execute --image "$image"
```

Both schedules use the same Environment, Environment Interface, Task and
Task Instance. Each Candidate answers four `choose_capacity` requests in
a fresh queue. Both finish all six jobs. Serving `[2, 2, 1, 1]` leaves
4, 2, 1 and 0 jobs waiting at successive ticks, for 7 job-seconds of waiting.
Serving `[1, 1, 2, 2]` leaves 5, 4, 2 and 0 jobs waiting, for 11 job-seconds.

Open `comparison.json` in the output folder. Only the `evaluation` mode
creates sealed runs with reports under `plans/early/` and `plans/late/`.
The [interactive Evaluation](#run-the-interactive-evaluation) below describes
the Docker providers, task and controller in more detail.

## Batch comparison with fixed capacity

In the batch example, one Candidate always serves one job per tick and
the other serves up to two. Six jobs arrive at the first of four ticks.
One Task maximizes completed jobs. A second Task minimizes total waiting
time, measured in job-ticks. Both score the same Environment version
through their declared `calls` sources.

| Capacity | Completed jobs | Backlog | Waiting job-ticks |
| --- | ---: | ---: | ---: |
| 1 | 4 | 2 | 14 |
| 2 | 6 | 0 | 6 |

## Generate and run the simulation

From the OptPilot checkout, choose an empty destination. The simulation itself
only needs the SimCraft wheel and its normal dependencies. Python 3.11 or newer
also lets the host run the OptPilot checkout with PyYAML installed.

```sh
queue_dir=/absolute/path/to/new-queue-project
uv run python catalog/simcraft_queue/run.py scaffold "$queue_dir"
uv venv --python 3.11 "$queue_dir/.venv"
uv pip install --python "$queue_dir/.venv/bin/python" --only-binary simcraft-worlds \
  'simcraft-worlds==0.2.0a1' 'PyYAML>=6.0.1'
"$queue_dir/.venv/bin/python" "$queue_dir/simulation/worker.py" --capabilities
printf '%s\n' '{"initial":{"arrivals":6,"ticks":4},"arguments":{"capacity":2}}' \
  | "$queue_dir/.venv/bin/python" "$queue_dir/simulation/worker.py"
```

Run the SimCraft project itself through the portable headless runner using the
same interpreter. The manifest uses the model's default capacity of one.

```sh
"$queue_dir/.venv/bin/python" -c \
  'import sys; from simcraft_worlds.workbench.project_runner import run_project; run_project(sys.argv[1])' \
  "$queue_dir/simulation"
```

## Drive the same model with a policy

`simulation/model.py` owns the `choose_capacity` request, `queue_tick` event
and JSON schemas. `build()` supplies the default policy. `build(external=True)`
pauses at the same decision points for a reply. A tick lasts one simulated
second. The four-tick reference emits four requests, even though the binding
accepts initial conditions of up to 100 ticks.

From the checkout, try the native in-process bridge on this trusted example.
It returns the measurements and event list without creating an Evaluation
or running Docker.

```sh
PYTHONPATH="$PWD/src:$queue_dir/simulation" "$queue_dir/.venv/bin/python" - <<'PYTHON'
import model
from optpilot.simcraft import run

capacities = iter([1, 2, 1, 2])
result = run(model, model.INITIAL, lambda observation: next(capacities))
print(result["metrics"])  # completed 6, backlog 0, waiting 10
PYTHON
```

## Run through OptPilot

Supply the immutable ID of a local Linux Docker image with Python, NumPy,
jsonschema and the same SimCraft wheel installed. For an offline build, start
from a local image containing compatible base dependencies, verify the wheel
SHA-256 in the provenance file and install the wheel with
`python -m pip install --no-index --no-deps WHEEL`. Record the base image
ID, the wheel SHA-256 and the resulting image ID. Use `docker image inspect
--format '{{.Id}}' IMAGE` to obtain the resulting image ID.

```sh
uv run python catalog/simcraft_queue/run.py run "$queue_dir" --image sha256:IMAGE_ID
```

The runner writes standard JSON definitions into `definitions/` and records
resource manifests and execution evidence under `ledger/`. Its JSON output
includes the shared Environment reference and both reports. Each Evaluation
opens a fresh batch system. Each call creates a fresh Coordinator inside the
fixed Docker execution. OptPilot's existing batch Adapter owns the authorization,
revocation and call receipts. The bridge passes `initial` to the model factory,
uses the Candidate value as the fixed capacity at each decision and returns
the final observations as an operation result.

The completed report is also saved to `report.json`. The scaffold's
`dependencies/simcraft-reference.json` records the supported revision and the
checks completed for this release. Qualify any new image independently.
The previous Docker reports cover the older SDK and remain archived with
their original version identifiers.

The batch reference covers a create-only lifecycle and one proactive operation.
The SimCraft model's tick publications stay inside its headless run.

Run the opt-in verification from the OptPilot checkout.

```sh
OPTPILOT_TEST_SIMCRAFT_PYTHON="$queue_dir/.venv/bin/python" \
OPTPILOT_TEST_SIMCRAFT_IMAGE=sha256:IMAGE_ID \
uv run python -m unittest discover -s tests/core -p test_simcraft_queue_reference.py
```

## Run the interactive Evaluation

Use a new project directory and the host interpreter with the pinned SimCraft
wheel installed. The Callback provider and Procedure run on that POSIX host.
The Candidate and Functions use an immutable image already available on a local
Linux Docker daemon. The image needs `python3`, a shell and the standard Linux
utilities used by Core's Docker providers. SimCraft is loaded by the host
interpreter.

```sh
interactive_dir=/absolute/path/to/new-interactive-queue
queue_image=$(docker image inspect --format '{{.Id}}' LOCAL_PYTHON_IMAGE)
uv run python catalog/simcraft_queue/run.py scaffold "$interactive_dir" --interactive

# Register the definitions and check provider readiness.
PYTHONPATH="$PWD/src" "$queue_dir/.venv/bin/python" catalog/simcraft_queue/run.py \
  run-interactive "$interactive_dir" --image "$queue_image" --review-only

# After checking that the review reports ready, authorize and run the fixed programs.
PYTHONPATH="$PWD/src" "$queue_dir/.venv/bin/python" catalog/simcraft_queue/run.py \
  run-interactive "$interactive_dir" --image "$queue_image"

# Verify the saved result independently of the model, Candidate and Score programs.
uv run python catalog/simcraft_queue/run.py verify-interactive "$interactive_dir"
```

The review writes fixed definition documents and the RuntimeSettings envelope
under `interactive-definitions/`. It saves definition references to
`interactive-registration.json` and the provider review to
`interactive-deployment.json`. The Procedure opens one queue and advances its
external clock. The Candidate answers each `choose_capacity` request with the
next value in `[1, 2, 1, 2]`, starting with the request emitted during Open.
Core ends the measurement at system time 4 using the declared periodic Task
Stop and scores the last `queue_tick` event. The verified sealed report is
saved in `interactive-report.json`.

| System time | Capacity | Completed jobs | Backlog | Waiting job-ticks |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 1 | 5 | 5 |
| 2 | 2 | 3 | 3 | 8 |
| 3 | 1 | 4 | 2 | 10 |
| 4 | 2 | 6 | 0 | 10 |

Use the same directory, interpreter and image to resume the same run after a
controller interruption. Use a fresh scaffold for a separate run. Core keeps
the Docker containers for provider reconciliation. See the [local deployment
API](../../docs/local-evaluation.md#prepare-drive-and-recover) for recovery.

For host integration, `register-interactive DIRECTORY` registers just the
EnvironmentInterface and Environment and returns the local Callback host
resolution. The Callback provider stores original request identities and
accepted replies. It rebuilds the deterministic queue from those inputs when
it resumes. The local interaction Evaluation uses one create-mode connection
with an exact system-clock Stop.

## Verify shared connections

Run the Callback Adapter protocol check using the same interactive scaffold and
host interpreter. It starts the frozen SimCraft Adapter as a POSIX subprocess.

```sh
PYTHONPATH="$PWD/src" "$queue_dir/.venv/bin/python" catalog/simcraft_queue/run.py \
  verify-shared "$interactive_dir"
```

The check opens a queue and connects a peer to its system ID. Both connections
subscribe to `queue_tick` and see distinct streams. The creator answers the
first two requests and revokes its assignment. The peer answers the third
request and disconnects. The creator then answers the fourth request and
terminates the queue. The creator sees ticks 1 through 4, and the peer retains
ticks 1 through 3. Copies of each shared event point to the same original
native event. The check saves the provider journal, observed stream receipts,
and `report.json` in a new `shared-queue-*` directory under the project.

This command verifies connection ownership and control at the Adapter boundary.
A shared Evaluation uses the lower-level interaction runner with an attached
Callback host. Core's exact system-clock Stop requires an independent create
connection, as used by `run-interactive`.

## Inspect recorded playback in OptPilot Desktop

From the checkout, use the pinned SimCraft interpreter set up above and choose
a destination that does not exist yet. The qualification runs the actual
queue model with local test providers for the Candidate and Functions, so it
can run without Docker.

```sh
playback_dir=/absolute/path/to/new-queue-playback
PYTHONPATH="$PWD/src" OPTPILOT_SIMCRAFT_PLAYBACK_DEMO="$playback_dir" \
  "$queue_dir/.venv/bin/python" tests/core/test_simcraft_shared_evaluation.py _qualify_imported
```

Open the generated `Recorded queue` project in OptPilot Desktop, then open an
Evaluation report and choose a measurement in its assignment details. The
recorded playback shows ticks 1–2 for the peer and ticks 3–4 for the creator.
Both measurements use the same simulated queue. The exported archive includes
the fixed model's HTML playback view and the event windows for both reports.

### Stage the standalone recorded demo

From a reviewed Core checkout on Linux or macOS, use a dedicated virtual
environment and a new destination. The staging script runs the public queue in
an isolated temporary directory. It verifies both sealed reports, their event
windows and the frozen model files before writing the project. The resulting
folder contains a read-only ledger, a bilingual guide, checksums and the Core
license. Keep its hidden `.optpilot` directory when sharing it. Use this same
command to regenerate the example at the intended release revision.

在经过审查的 Core 源码目录中运行以下命令。使用 Linux 或 macOS，在隔离的临时环境中
生成新的示例账本。生成的目录可以在客户端打开，无需在线运行仿真。复制时请保留
隐藏的 `.optpilot` 文件夹。通过包内的 `README.md` 可以查看中英文使用说明。

```sh
scratch=$(mktemp -d /tmp/optpilot-public-queue.XXXXXXXX)
uv venv --python 3.12 "$scratch/sdk"
printf '%s\n' 'simcraft-worlds==0.2.0a1 --hash=sha256:3fa76a11d22a5d54c01229a890ecb874f61147650bf164daf37c49a6db57c896' \
  > "$scratch/simcraft-requirements.txt"
uv pip install --python "$scratch/sdk/bin/python" --require-hashes --no-deps \
  --only-binary :all: -r "$scratch/simcraft-requirements.txt"
uv pip install --python "$scratch/sdk/bin/python" 'numpy>=1.24,<3' 'jsonschema>=4.23,<5' 'PyYAML>=6.0.1'
uv pip check --python "$scratch/sdk/bin/python"
PYTHONPATH="$PWD/src" "$scratch/sdk/bin/python" catalog/simcraft_queue/stage_recorded_demo.py \
  --scratch "$scratch" /absolute/path/to/Recorded-Queue
```
