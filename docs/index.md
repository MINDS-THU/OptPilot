# OptPilot

OptPilot Core is an open-source Python library and command-line tool for comparing programs, policies and parameter settings. You define what can change, which cases it will face and how to measure the outcome. OptPilot records each trial’s result alongside the exact inputs that produced it.

This reference follows the Core 0.3.0 development checkout. See [installation](installation.md) for the Core setup or the [Desktop first-run guide](https://minds-thu.github.io/OptPilot/docs/start) for the graphical workspace.

## Start with factory dispatch

In the headless Three-floor Machining & Assembly Plant model, a free vehicle can take a nearby pickup or go farther to serve more urgent work. Three dispatch rules faced the same five seeds at normal demand, and all **15 trials** completed. Travel first shipped an average of **19.2 lots per simulated hour**. Individual runs ranged from **5 to 33**, a reminder to read the trials as well as the average.

[Run the comparison and read the results](case-study-asteria.md) · [Inspect the recorded trials](case-studies/asteria.json)

The example uses the manifest-based experiment workflow below. To see how an edit affects a reviewed study, [inspect both versions of one dispatch rule](https://minds-thu.github.io/OptPilot/blog/frozen-dispatch-review/).

## How it works

1. **Define the test.** A *Task* specifies the candidate interface and the grader. Each *Instance* supplies a particular case. A *Suite* names the cases to run together.
2. **Choose what to compare.** A *Study* selects cases, candidates, metrics and execution settings. Reviewing it saves the exact versions. For a search, also choose a generator and its proposal budget. The task specifies which scores the generator may receive as feedback.
3. **Use the results.** A *Run* evaluates the reviewed design. Inspect individual trials, failed attempts and coverage alongside averages. When a resource is scarce, the run record also shows which work obtained it. The choice of representative cases and a meaningful grader belongs to the experiment author.

Use the CLI to script repeated evaluations and inspect saved versions, trial results and grader evidence.

## Choose your next step

| If you want to… | Start here |
| --- | --- |
| Write a grader and compare parameter settings | [Build a factory staffing experiment](tutorial-package.md) |
| Run a definition-v1 evaluation on a simulator that asks for decisions | [Run the interactive SimCraft queue](https://minds-thu.github.io/OptPilot/docs/interactive-evaluation) · [Local evaluation API](local-evaluation.md) |
| Share one instrument between trials | [Register and allocate a simulated colorimeter](resource-tutorial.md) |
| Try candidates proposed by a generator | [Run a search with feedback](generate-and-optimize.md) |
| Evaluate an agent or bring in an existing job | [Harbor and external results](external-results.md) |
| Understand exactly what a score represents | [Experiment model](concepts.md) · [Reading results and evidence](evidence.md) |
| Look up a field or command | [Manifest](configuration.md) · [CLI](cli.md) |
| Diagnose local setup or share a comparison | [Diagnostics and reports](diagnostics-and-reports.md) |
| Understand the code or make a contribution | [Architecture](architecture.md) · [Development](development.md) |
| Resolve a setup or execution failure | [Troubleshooting](troubleshooting.md) |
