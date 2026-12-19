# Simulation scene captures

These 1600 × 900 WebP images show the OptPilot simulation viewers with their interface controls hidden. The scenes use synthetic inputs and illustrate modeled behavior. The same three main images are used on the website and in both GitHub READMEs.

| Image | View | Source state |
| --- | --- | --- |
| [wafer-fab.webp](static/media/scenes/wafer-fab.webp) | Photolithography area | Normal scenario, lookahead dispatch, seed 20261216, 23 h 27 m 30 s elapsed |
| [automated-lab.webp](static/media/scenes/automated-lab.webp) | Instrument and sample handling area | Normal scenario, lookahead dispatch, seed 20261216, 3 h 6 m 40 s elapsed |
| [asteria-factory.webp](static/media/scenes/asteria-factory.webp) | Three floors in an exploded view | Initial state, demand multiplier 1.0, seed 17 |
| [asteria-machining.webp](qa-media/scenes/asteria-machining.webp) | CNC centers and roller conveyors | The same plant state, viewed from the manufacturing floor. Kept as acceptance evidence. |

## Receiving-area clip

The [WebM](qa-media/scenes/forklifts-receiving.webm) and [MP4](qa-media/scenes/forklifts-receiving.mp4) are acceptance captures of the receiving floor from a fixed overhead camera in the packaged OptPilot Desktop 0.3.0 macOS arm64 candidate. The viewer uses Environment v3 and the default balanced dispatch run with seed 42. We sampled the saved preview every quarter-second from 9 to 19 simulated seconds and encoded the same sequence at 24 frames per second, without audio. The [poster](qa-media/scenes/forklifts-receiving.webp) shows simulated second 13.

## Rendering and asset credits

The OptPilot viewers render these scenes with [Three.js](https://threejs.org/) (MIT, Copyright © 2010-2026 three.js authors). The notices below identify the models, data and references used by the viewers. They grant no separate license for the WebP images.

**Wafer fab.** OptPilot modeled the equipment exteriors and placed them in a synthetic layout. The process data draws on the [SemiconFab benchmark simulator](https://github.com/jinjiefan2020/SemiconFab/tree/6d4e4225dddccf9f45319c5ac3980750d4064351/benchmark/simulator). The [benchmark configuration](https://github.com/jinjiefan2020/SemiconFab/blob/6d4e4225dddccf9f45319c5ac3980750d4064351/LICENSE) is licensed under Apache-2.0, Copyright 2026 SemiconFab Benchmarking Consortium.

**Automated lab.** OptPilot modeled the instruments using visual references including [Figure 1a](https://pmc.ncbi.nlm.nih.gov/articles/PMC13459762/figure/fig1/) from Junyi Zhou et al., [*Multi-task scheduling of self-driving laboratories under scientific constraints*](https://doi.org/10.1039/D6SC03892A), *Chemical Science* (2026). The article is licensed under [CC BY-NC 3.0](https://creativecommons.org/licenses/by-nc/3.0/). This capture uses the lab viewer’s mobile-robot fallback.

**Three-floor machining and assembly plant.** The plant views use OptPilot’s adaptation of the Asteria multi-floor factory viewer. OptPilot modeled the new equipment in Blender using industrial machinery and logistics equipment as visual references. Manufacturer reference photos and CAD meshes are absent from these captures.

**Robot arms in the lab and plant viewers.** The UR5e geometry comes from [MuJoCo Menagerie](https://github.com/google-deepmind/mujoco_menagerie/tree/526cc497b73413ecd990200b926be9357c6e6b26/universal_robots_ur5e). [BSD 3-Clause license and disclaimer](https://github.com/google-deepmind/mujoco_menagerie/blob/526cc497b73413ecd990200b926be9357c6e6b26/universal_robots_ur5e/LICENSE). Copyright 2018 ROS Industrial Consortium.
