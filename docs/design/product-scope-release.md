# Explaining OptPilot across domains

## Product statement

OptPilot is a workbench for optimizing decisions in complex systems. A design change can alter the work that the system admits, the work that competes for a resource, and the decisions made during execution. OptPilot lets people and agents define each decision against an explicit system interface, compare changes under known conditions, and trace the observed results to exact inputs and versions.

Design, scheduling and control are useful examples of where decisions occur. A project can represent one decision, several coupled decisions, or a decision hierarchy suited to the system. The project supplies its environment, decision boundary and criteria.

## Reader journey

| Surface | Reader question | Content and proof |
| --- | --- | --- |
| Website opening | What is this for? | Show how decisions interact in several domains. Use conceptual examples with labelled connections and no invented outcomes. |
| Website method section | How does it help with those dependencies? | Show how Interface, Environment, Task, Instance, Candidate and Evaluation link changes to measurements. Explain what an agent can propose and what the project fixes. |
| Measured examples | What makes this credible? | Give the reporting agent and three Desktop projects comparable visibility. Name a real decision, a meaningful outcome or constraint, and a way to inspect the evidence. |
| Product and Core documentation | How do I model and evaluate my own system? | Start from the boundary and observable consequences. Explain when to hold other decisions fixed and when to evaluate interacting changes together. Then introduce the supported execution paths and requirements. |
| Engineering notes | What is worth examining in depth? | Lead with evaluation design, recorded evidence and how to reproduce it. Put narrow engineering parameters in the source or in a linked case note where they are necessary. |
| Desktop welcome | Where do I begin? | Keep the original atlas, library and core abstraction diagram. Make the scope and the existing guide clear from first launch. Retain the same labels and interactions in both languages. |
| Desktop example projects | Can I do this with my own project? | Show the same graph, editors, report and preview used for an ordinary folder. Preserve blank initial chats. Use only real project files, versioned definitions, recorded measurements and replay assets. |

## Website direction

The first viewport pairs a short editorial statement with a decision diagram. A reader can switch among an agent workflow, a laboratory, a power grid and a communication network. Each diagram names the three illustrative decisions, labels the mechanisms connecting them, and names observable consequences. The concept drawing uses paper and ink in light mode, with a coherent dark equivalent. Existing typography and brand colors carry through. Lines connecting decision rows and a distinct feedback mark carry the explanation across breakpoints. Mobile keeps the same sequence in one column.

The model diagram and the experimental evidence have separate roles. The product model explains what gets defined and fixed. The reporting case shows the recorded effect of changing an architecture and its capacity assumptions. Real scene images belong with the three physical examples. Use the existing Docusaurus stack and localized copy. Keep interactions brief and optional, with keyboard support and no reliance on animation.

## Evidence and boundaries

- The reporting project compares tool composition, admission and retries. It uses real SQLite queries, synthetic records and modeled workload timing. Show recorded observations with the relevant capacities and scope. Keep it distinct from a live model benchmark.
- The lab connects fixture placement and handoff design with access to shared equipment and commissioning qualification. Show verified candidate and outcome labels before selecting a number.
- The fab connects lot sequencing, overhead transport, buffers and batch starts within a fixed layout. Show the effect on a shared constraint and the measured trade-off.
- The plant connects order release, dispatch, shared transport and recovery. Show a useful aggregate and a second outcome that explains the cost. Keep vehicle geometry out of the main narrative.
- Power and communications sketches show possible project boundaries. Add measured claims only when a runnable project and its recorded evidence exist.
- A report refers to the fixed environment used for its measurement. Preview opens the selected current environment. Name the specific evaluation when making replay claims.

## Review gates

1. A reader can identify the scope, the problem caused by coupled decisions, and the role of the definitions from the first two sections, in English or Chinese.
2. Every case claim maps to a named artifact or run. Illustrations, simulated time and measured values are clearly identified.
3. Desktop stays on ordinary project flows. Managed copies and the same projects opened from a folder show equivalent graph, report and replay behavior.
4. Build the site and reference strictly. Test mobile, desktop, both locales, keyboard controls, reduced motion and real case links. Check the packaged Welcome and model diagram when Desktop source changes.
5. Keep release and deployment separate from the review. No publication or remote handoff is part of this design change.
