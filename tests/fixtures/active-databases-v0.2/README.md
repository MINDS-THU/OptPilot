# Unversioned Core v0.2 database fixtures

These fixtures were captured from the unmodified Core at commit
`353c5e594d1d72a8935258b5e6321b53b542adad`, before active-store migrations.
Keep them independent of the current migration definitions.

- `experiments.sql`, `resources.sql`, and `ssh-targets.sql` preserve the original
  schema, including optional experiment tables. Tests add representative data
  before opening these databases with the current Core.
- `evaluation.sql` is an SQLite dump of an actual completed native evaluation
  created by that Core checkout. Its frozen grader doubles a candidate's `x`
  value of 3 and returns a score of 6 with a `legacy-evidence` receipt. It
  retains the original review, source blob, trial, and attempt evidence. The
  migration test reads the historical result and executes a new run using only
  these frozen inputs, without a working project or grader on disk.

The dump's timestamps, identifiers, and original process evidence are fixed test
data. Do not regenerate these fixtures using the current schema as that would
stop testing compatibility with the released layout.
