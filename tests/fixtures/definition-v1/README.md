# Definition v1 contract fixtures

`material/` wraps the approved material example's payloads in the implementation
document format. `index.json` maps the original example's reference names to
files and records the source digest. The payloads are unchanged.

These fixtures cover all eight persisted definition kinds and the separate
RuntimeSettings document. They validate fields and local constraints. Their
symbolic references are not installed resources, and validation does not execute
the material experiment or claim a ready laboratory connection.

Core tests, Desktop protocol tests and generation-template tests can consume the
same files. The index is a test-fixture index, not a new project manifest format.
