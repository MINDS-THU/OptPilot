# Architecture regression probes

These self-contained probes capture design decisions for the retained runtime. CI
runs their tests alongside the Core suite. The production runtime lives under
`src/optpilot/`.

| Contract | Probe | Test |
| --- | --- | --- |
| Realm transactions and recovery | `realm_ledger_spike.py` | `test_realm_ledger_spike.py` |
| Deterministic tree capture and garbage collection | `tree_snapshot_spike.py` | `test_tree_snapshot_spike.py` |
| Runtime and preview bindings | `runtime_binding_spike.py` | `test_runtime_binding_spike.py` |
| Operator jobs and Study handoff | `operator_job_spike.py` | `test_operator_job_spike.py` |
| Remote content retention and export | `remote_content_spike.py` | `test_remote_content_spike.py` |

Run the probe tests from the repository root.

```sh
uv run python -m unittest discover -s tests/core -p 'test_*_spike.py'
```

The probes use fake providers and synthetic data where needed. The tree capture
suite includes APFS-specific cases that skip on other filesystems. Tests beneath
`tests/core/` also exercise the production runtime independently.
