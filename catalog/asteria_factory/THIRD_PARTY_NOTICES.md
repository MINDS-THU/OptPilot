# Third-party notices

The Asteria `model.py` and `research.json` are adapted from the user's project
and redistributed under Apache-2.0 with the project owner's explicit
authorization. The package-specific modifications are described in
`SOURCE_PROVENANCE.md`; the model source also carries a modification notice.

The simulation runtime imports `simforge-worlds` from the SimCraft repository,
pinned to commit `096e6808e16ba156b2a1a26ee3fa6748ec68bec4`. SimCraft is licensed
under Apache-2.0. The exact dependency source and revision are recorded in
`SOURCE_PROVENANCE.md`.

`simulator/workbench.json` is example runtime metadata adapted for this package.
It sets the one-hour headless run configuration and is not part of the
authorized Asteria simulation-source files.

The 3D scene assets from the local Asteria workbench are not included in this
headless experiment package. No Kenney CC0 or MuJoCo Menagerie BSD-3-Clause
assets are redistributed here.
