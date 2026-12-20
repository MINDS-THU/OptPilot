# Dispatch during overhead vehicle maintenance

Four of the wafer fab’s 24 overhead vehicles are out for maintenance. When
a carrier needs to move, should you send the vehicle that has been idle
longest (`oldest`) or the one predicted to reach pickup first (`nearest`)?

Both rules use the nearest available stocker. The model measures stocker
distance along the directed rail network. For vehicles, `cost` is the
predicted time to pickup in seconds, including delays from rail reservations.

## Rebuild the definitions

Use a trusted, unmodified **Wafer Fab** project from OptPilot Desktop 0.3.0.
Set `FAB` to the imported directory containing `study-index.json`,
`optpilot.sources.json`, `sources/`, `definitions/`, `.optpilot/` and
`experiment.py`. Commands that load the model execute Python from
that project. Run the examples from the Core repository root with new
output paths each time.

For a first example, [first_steps.py](first_steps.py) reads the
interface from a copy of the trusted model, saves it in `demo-store`, and
prints the version ID, operations and events. Run this optional step after
setting `FAB` and before registering the full study in a separate store.

```sh
export FAB="/path/to/Wafer Fab"
uv run --python 3.11 --with simcraft-worlds==0.2.0a1 --with mujoco==3.12.0 \
  python -m catalog.wafer_fab.first_steps "$FAB"
uv run --python 3.11 --with simcraft-worlds==0.2.0a1 --with mujoco==3.12.0 \
  python -m catalog.wafer_fab.define "$FAB" fab-definitions
uv run --python 3.11 optpilot definition graph --store fab-definitions
```

[define.py](define.py) freezes the sources in a separate store. Each call
to `register_definition` returns a version ID in `ref`. Look for **eight
versions** in the graph. The first four are shared. Each policy gets its
own candidate and evaluation.

| Definition | What it fixes in this study |
| --- | --- |
| `EnvironmentInterface` | Four operations for tool assignment, vehicle dispatch, storage and furnace batching, plus the `finished` event. |
| `Environment` | The fab model that implements the interface and the `provider.py` command Core uses to start it. |
| `Task` | The controller answers `assign_oht` and `select_stocker` requests. Score the final event by maximizing shift output and minimizing the last lot’s exit time. |
| `TaskInstance` | Both policies have 20 vehicles and 48 hours to finish 360 lots, including 23 hot lots, and 7,482 processing steps. Only the first 12 hours count toward shift output. |
| `Candidate` | Bind the task’s decisions to `controller.py` and choose a vehicle policy. The instance’s default strategy still handles tool assignment and furnace batching. |
| `Evaluation` | Pair one candidate with the shared environment, instance and procedure. |

The script checks all eight IDs against `study-index.json` and stops here.
It reuses the project’s parameter schema, timing and scoring functions, so
the instance values must match the schema in the task template.

## Reproduce the comparison

The project’s `experiment.py` uses its own saved versions independently of
`fab-definitions`. It runs locally without Docker and writes a JSON file
without creating a formal evaluation run.

```sh
uv run --python 3.11 --with simcraft-worlds==0.2.0a1 --with mujoco==3.12.0 \
  python "$FAB/experiment.py" --project "$FAB" \
  --task wafer-fab-capacity-task --output fab-results.json
```

Compare `score.shift_completed` and `score.last_s` under `runs`.
The second metric is elapsed time in seconds, converted here to hours,
minutes and seconds.

| Vehicle selection | Lots finished by hour 12 | Last lot out |
| --- | ---: | ---: |
| Longest idle (`oldest`) | 95 | 31 h 59 min 14 s |
| Earliest predicted pickup (`nearest`) | 95 | 31 h 04 min 22 s |

The first 627 decisions match. The rules first disagree after 20 hours
and 37 minutes, well past the shift cutoff. For lot L0058, `oldest` sends
V08, idle for 20.7 seconds. V09 has been idle for only 11.7 seconds, but
its predicted pickup time is 155 seconds compared with 203 for V08, so
`nearest` sends V09. Over this release schedule, both runs meet all three
completion requirements and the last lot leaves about 55 minutes earlier
with `nearest`.
