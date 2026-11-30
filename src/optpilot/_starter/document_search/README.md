# Compare two document rankers

This offline example compares word matching and BM25 on five fixed help queries.
It uses Python's standard library and needs no accounts, Docker or network access.

Run the authored comparison:

```sh
optpilot experiment run --project . --study compare-rankers
```

Inspect the returned run ID:

```sh
optpilot experiment detail --project . RUN_ID
optpilot experiment report --project . RUN_ID --output comparison.html
```

`optpilot demo .` runs the same study and prints a readable summary. It preserves
previous runs in `.optpilot/experiments`. Change `word_count.py`, run again, and
inspect the saved versions to see exactly what changed.

The grader checks every candidate returns each document ID once. It records the
rank of the expected document, top-one accuracy and reciprocal rank. This tiny
teaching dataset does not establish that either method wins on general retrieval
tasks. The private relevance labels are kept from the candidate API; this is an
experimental contract, not a sandbox against malicious local code.

Native evaluations execute trusted Python code with your user's permissions.
