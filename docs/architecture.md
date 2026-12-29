# Architecture

## Package layout

| Module | Responsibility |
|---|---|
| `cli` | Argument parsing, task loading and provider selection |
| `config` | Validated configuration, profiles and exchange milestones |
| `orchestration.search` | Pure search policy: direction tree, exchange schedule, decisions and parent selection |
| `orchestration.planning` | Call and cost estimates for `preview` |
| `workers.protocol` | Validation of model responses and output schemas |
| `workers.worker` | Private views, prompt rendering and the proposal worker |
| `providers` | The `Reply` contract, the scripted provider and the Codex CLI adapter |
| `evaluation.task` | Task definition and the demo task |
| `evaluation.scoring` | Results, result validation and the built-in scorer |
| `evaluation.evaluator` | Evaluation service with caching, limits and its own journal |
| `evaluation.external` | Sandboxed adapter for external checkers |
| `runtime.engine` | Concurrent dispatch, replay, audit, pause and fork |
| `runtime.state` | State machine shared by execution and replay, and report generation |
| `runtime.accounting` | Shared budget and usage estimates |
| `storage` | Append-only, hash-linked logs and content-addressed blobs |
| `serialization`, `process` | Canonical JSON, digests and subprocess cleanup |
| `prompts/` | Prompt templates, one per role type |

Search policy does not depend on providers, evaluation or storage. Providers receive one private request and never hold a run or evaluator handle.

## Run lifecycle

1. `Run` writes a manifest with the configuration, task and identity digests.
2. Coordinator calls assign one fixed direction to each track. The initial artifact is scored once.
3. The engine admits work against the shared budget. Workers propose artifacts and the evaluator scores them.
4. When a milestone is crossed, the current bests are frozen and offered to other tracks. Receivers decide before their next round.
5. The run stops on completed rounds, an exhausted budget, a pause or an error. Unless paused, the winner is scored on held-out instances when the task provides them, otherwise on the training instances.

Every step passes through `State` and is logged with its effect. Replay repeats the same transitions from the log and compares the effects, so an audit makes no provider or evaluator calls.

## Run directory

| Path | Contents |
|---|---|
| `events` | Ordered, hash-linked state transitions |
| `journal` | Independent evaluator ledger |
| `blobs/` | Prompts, views, artifacts and results by digest |
| `report.json` | Deterministic run report |
| `winner.txt` | Best eligible artifact, if any |

## Method identity

A manifest records digests of the prompts and of the source files listed in `METHODS` in `runtime/engine.py`. Audit, resume and fork reject a run whose search methods or Python environment differ, so audit a run with the version that created it. A changed `runtime/engine.py` alone can be approved with `resume --approve` on a paused run. Add any new module that affects search behavior to `METHODS`.
