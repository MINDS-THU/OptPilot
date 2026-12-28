# Source provenance

## Original scenario

The Asteria factory is a synthetic scenario. The original design brief specified
three 80 m × 55 m floors, their production stages, two freight elevators and a
central goods lift. The simulator treats all three as single-carrier lifts.
The project authors set the arrival, processing, failure and rework parameters.
The original modeling records identify no reference plant, published dataset or
paper as the basis for those values.

The original 3D scene used [MuJoCo Menagerie's UR5e](https://github.com/google-deepmind/mujoco_menagerie/tree/8161bba264d7fa7c99ca301e91e7fb44737676ad/universal_robots_ur5e)
for assembly arms and [Kenney Factory Kit](https://kenney.nl/assets/factory-kit)
for some machinery and conveyors. These assets supplied visual geometry only.

## OptPilot adaptation

The source project is the generated Asteria directory
`des_robotics_social_sim/projects/asteria-multi-floor-smart-factory-ceff0a09d40c`,
which has no VCS revision. The user explicitly authorized public redistribution
of its root `model.py` and `research.json` under Apache-2.0 for this OptPilot
example. The package's integration base is the Asteria project's existing
`optpilot-experiments/simulator/model.py` and `research.json`, whose exact hashes
are recorded separately in `source-manifest.json`.

The packaged `simulator/model.py` and `simulator/research.json` are adapted
copies, not byte-for-byte copies. Relative to the root simulation source, the
existing experiment adapter defines the OptPilot dispatch contract and routes
the configured native dispatch mode internally. This package copy also removes
a legacy external-dispatch guard and applies two comparison controls: the task
observation exposes the 16 oldest unassigned tasks regardless of dispatch
policy, and candidate observations omit the built-in dispatch-mode field. The
package uses a one-hour horizon while retaining the source model's arrival,
process, fault and quality random streams. Its headless driver applies the
model's two-, three- and five-second decision schedules to the same factory
state used by the workbench integration. `source-manifest.json` records hashes
for the root sources, experiment adapter and packaged files.

The packaged model also keeps a single arrival waypoint when a vehicle is
already within the route tolerance of its target. This lets the next simulation
tick start service in place, including repeat charging and same-site pickups.

`simulator/workbench.json` is example runtime metadata adapted for a headless
one-hour OptPilot run. It points to `model:build`, references the packaged
research contract and omits the upstream visualizer path. It is not represented
as one of the two authorized simulation source files.

The model retains optional SimCraft workbench entry points for the original
simulation integration. The OptPilot command-line studies use the headless
driver directly.

This is a queue, capacity and kinematic model. Its energy values are authored
estimates. It is not calibrated plant data, rigid-body physics, collision
certification or an industrial controller. 3D assets are excluded.
