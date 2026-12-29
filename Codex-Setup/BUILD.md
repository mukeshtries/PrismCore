# Build contract

Create a runnable, local, task-independent system that improves candidate artifacts against a trusted evaluator. Start from an empty application. Use Python 3.11+ and the standard library where practical. These are engineering choices. No existing codebase or external source is required.

## Deliverables

| Area | Contract | Evidence |
|---|---|---|
| Coordination | `spec/search.md` | Fixed direction tree, independent concurrent tracks, scheduled exchanges, correct winner |
| Worker and backend | `spec/calls.md`, `prompts/` | Fresh proposals, structured outputs, scripted provider and real Codex adapter |
| Task and runtime | `spec/runtime.md` | Working scorer, bounded execution, isolation, accounting, replay, pause, resume and fork |
| Verification | `checks/acceptance.md` | Automated tests against supplied data and an offline end-to-end run |

Load each contract when implementing its area. Complete all rows. Use one compact package with separate coordination, worker, task and runtime boundaries. In the worker, make context construction, proposal generation and loop control independently replaceable. Inject the model provider, evaluator and clock. Keep search policy out of the evaluator.

## User interface

Expose one CLI with help, validated configuration and commands to preview cost, run, pause, resume, fork, audit and report. Provide a tiny deterministic optimization task with a real scorer, a scripted model and a documented external-task adapter. Run the full path offline. The demo should exercise useful and harmful proposals, cache reuse and at least one real exchange. Never hardcode a winner or special-case fixture identifiers.

Document exact commands in `RUN.md`, including a new task example and how to opt in to live execution. Record the chosen defaults, deviations and resource limits. Keep the original setup files intact. The optional experiment notes in `spec/experiments.md` are for future benchmark runs only. Do not download suites, ingest third-party systems or launch live runs during this build.

## Finish

Run discovery for the whole offline test suite, the demo twice with the same seed and a read-only audit. Check the generated artifacts. Fix failures and rerun. Give a brief final report with commands, pass counts, winner trace, calls by role, real versus simulated tokens and unverified behavior. A plan, scaffolding or mocked scoring alone is incomplete.
