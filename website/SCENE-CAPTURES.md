# Simulation scene captures

These 1600 × 900 WebP images show the OptPilot simulation viewers with their interface controls hidden. The scenes use synthetic inputs and illustrate modeled behavior. The same three main images are used on the website and in both GitHub READMEs.

| Image | View | Source state |
| --- | --- | --- |
| `wafer-fab.webp` | Photolithography area | Normal scenario, lookahead dispatch, seed 20261216, 23 h 27 m 30 s elapsed |
| `automated-lab.webp` | Instrument and sample handling area | Normal scenario, lookahead dispatch, seed 20261216, 3 h 6 m 40 s elapsed |
| `asteria-factory.webp` | Three floors in an exploded view | Initial state, demand multiplier 1.0, seed 17 |
| `asteria-machining.webp` | CNC centers and roller conveyors | The same Asteria state, viewed from the manufacturing floor |

The wafer fab uses a synthetic equipment layout with OptPilot-modeled exteriors. Its process data is based on the [SemiconFab benchmark simulator](https://github.com/jinjiefan2020/SemiconFab/tree/6d4e4225dddccf9f45319c5ac3980750d4064351/benchmark/simulator) under Apache-2.0. The lab uses OptPilot equipment modeled with [published USTC references](https://pmc.ncbi.nlm.nih.gov/articles/PMC13459762/figure/fig1/) and the lab viewer's mobile-robot fallback. The laboratory and factory use the [MuJoCo Menagerie UR5e](https://github.com/google-deepmind/mujoco_menagerie/tree/526cc497b73413ecd990200b926be9357c6e6b26/universal_robots_ur5e) under BSD 3-Clause terms.

The new Asteria equipment was modeled for OptPilot in Blender using industrial machinery and logistics equipment as visual references. See the bundled viewer notices for asset details. Manufacturer reference photos and CAD meshes are absent from these captures.
