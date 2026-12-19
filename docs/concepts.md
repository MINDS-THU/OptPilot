# The experiment model

A factory changes its dispatch rule and ships more lots. The increase is
interpretable when you know which model, arrivals, seed and scoring rule
produced each number. OptPilot records those inputs along with the available
measurements.

## What stays fixed?

An **Environment Interface** declares operations and events. An **Environment**
implements a fixed version of that interface. A **Task** specifies the
decisions available to a Candidate and the functions used to measure its
performance. A **Task Instance** supplies one case, such as demand, starting
inventory and a seed. A **Task Suite** can collect several cases.

A **Candidate** supplies values or decision programs for a specific Task.
In the three-floor plant, one Candidate chooses urgency-first dispatch,
while another balances vehicle travel, urgency and lift use. To separate the
effect of the choice from changes to the simulation, compare on the same
Instance and Environment, with independent initialization.

## What did we choose, and what actually ran?

A definition-v1 **Evaluation** selects fixed versions of its inputs and
defines assignments, procedures and reporting. The graph displays these
dependencies. A saved **run** has its own execution history, measurements
and reports. A single report can contain scores for more than one
measurement. From a score, follow the measurement ID to its Candidate,
Instance, Environment and evidence. Use [the factory walkthrough](evidence.md)
to see how this works for a saved comparison.

A saved definition can have a series of versions. The artifact ID identifies
the definition across revisions. A version reference identifies the exact
document, dependency references and saved resources for one revision.
Editing a model creates a new version when it is registered. Earlier
measurements keep their original versions.

## How the public headless example records evidence

The [public dispatch case study](case-study-asteria.md) uses a manifest-based
Study. A **review** resolves a Study's cases and Candidates to exact versions
before execution. A **Run** executes that review. A **Trial** measures one
Candidate version on one Instance version for one repetition. A retry adds an
Attempt at the same coordinate. A new repetition adds another Trial.

The public Study and the Desktop Evaluations are separate records. The
public model asks for a dispatch action every two simulated seconds and
retains action counts and episode results. The Desktop example can
retain scored measurements with event and model-frame playback.
