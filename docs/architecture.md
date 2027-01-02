# Architecture

## Package layout

| Module | Responsibility |
|---|---|
| `cli` | Argument parsing, task loading and provider selection |
| `config` | Validated configuration, profiles and exchange milestones |
| `orchestration.search` | Pure search policy: direction tree, exchange schedule, decisions, the two exchange rules and parent selection |
| `orchestration.adaptive` | The adaptive method: the measure of a round, exchanges on progress, priorities, grace branches and redirects |
| `orchestration.fork_flush` | The schedule of Fork-and-Flush, the paper's multi-agent control |
| `orchestration.planning` | Call and cost estimates for `preview` |
| `workers.protocol` | Structural validation of directions and decisions, and output schemas |
| `workers.worker` | Builds each request: prompt and workspace files for directions, workers and receivers. Holds the step limit of a round |
| `workers.outline` | Lists the parts of code files and their line numbers for the worker's prompt |
| `workers.tune` | The tuning script that every worker finds in its workspace. It runs there alone |
| `providers.base` | The `Request` and `Reply` contract, writing a workspace and collecting the artifact |
| `providers.scripted` | Deterministic offline provider that edits the artifact file in a workspace |
| `providers.cli` | What the agent CLI adapters share: one try per call, as one process tree |
| `providers.codex` | Codex CLI adapter: tool-free direction calls, agent calls under a permission profile, preflight |
| `providers.claude` | Claude Code adapter: the same calls under its own sandbox, preflight |
| `providers.cursor` | Cursor CLI adapter: the same calls under its own sandbox and a subscription login, preflight |
| `providers.messages` | Local stand-in for the Claude API. The preflight of `providers.claude` and the tests use it |
| `providers.connect` | Local stand-in for Cursor's agent service. The preflight of `providers.cursor` and the tests use it |
| `evaluation.task` | Task definition, task files and the demo task |
| `evaluation.scoring` | Results, structural result validation and the built-in scorer |
| `evaluation.evaluator` | Evaluation service with caching, its own concurrency limit, core pinning and its own journal |
| `evaluation.external` | Runs the task's trusted driver and checks the evaluator's digests |
| `evaluation.sandbox` | Launcher that runs one untrusted candidate process under the task's limits |
| `runtime.engine` | Concurrent dispatch, completion-order commits, replay, audit, pause and fork |
| `runtime.state` | State machine shared by execution and replay, and report generation |
| `runtime.accounting` | Shared budget and usage estimates |
| `runtime.access` | Observational audit of recorded commands |
| `process` | Stopping a process with everything it started |
| `prompts/` | Prompt templates, one per role type, and the isolation instruction |

PrismTrace is a separate package in `prismtrace/`. PrismCore imports it, never the reverse.

| Module | Responsibility |
|---|---|
| `prismtrace.storage` | Append-only, hash-linked logs and content-addressed blobs |
| `prismtrace.serialization` | Canonical JSON and digests |
| `prismtrace.trace` | The `trace` stream and its contents |
| `prismtrace.capture` | Watches worker workspaces and times evaluations during a run. Never raises into the run |
| `prismtrace.stages` | Builds the stage files from a run directory alone |
| `prismtrace.cli` | `prismtrace report` |

Search policy does not depend on providers, evaluation or storage. Providers receive one private request and never hold a run or evaluator handle. Framework code holds no task-specific limit: limits come from the task, the run configuration or the paper.

## Run lifecycle

1. `Run` writes a manifest with the configuration, task and identity digests.
2. Tool-free direction calls assign one fixed direction to each track. The initial artifact is scored once.
3. The engine admits work against the shared budget. For each worker round `State` builds a request: a prompt and the files of a private workspace. The provider writes the files into a fresh directory, the agent edits the artifact file in place, and the provider reads that file back. The evaluator scores it on its own pool.
4. When a milestone is crossed, the current bests are frozen and offered to other tracks. The adaptive method has no milestones: a weak round or a breakthrough causes the exchange, and the offers are the candidates that introduced an idea. Each receiver is an agent whose workspace holds its track's best and one folder per offer. Receivers decide before their next round. With an exchange rule there is no receiver: `State` applies the rule when the track starts its next round.
5. Results are committed as they complete, so one slow track does not delay the others.
6. A call that fails for infrastructure reasons is held and retried. The run stops on an exhausted budget, completed rounds when a round count is set, a pause or an error, but only pauses while a call is held. Unless paused, the winner is scored on held-out instances when the task provides them, otherwise on the training instances.

Every step passes through `State` and is logged with its effect. A call's start event records its prompt digest and its file manifest as blob digests. Replay repeats the same transitions from the log, rebuilds every request and compares the effects, so an audit makes no provider or evaluator calls.

Each segment ends with two checks. The access audit lists recorded commands that reached outside their workspace. It is a report and changes nothing. The evaluator's files are compared with their recorded digests, and a mismatch is the only thing that invalidates results.

Replay, resume, fork and audit read `events`, `journal` and `blobs/` only. The trace has its own directory for contents, so nothing that happens to it can affect them.

## Run directory

| Path | Contents |
|---|---|
| `events` | Ordered, hash-linked state transitions |
| `journal` | Independent evaluator ledger |
| `blobs/` | Prompts, workspace files, replies with their tool events, artifacts and results by digest |
| `trace` | Hash-linked record of code versions and scoring times |
| `trace_blobs/` | The contents that `trace` refers to, by digest |
| `prismtrace/` | One JSON file per search stage |
| `report.json` | Deterministic run report |
| `winner.txt` | Best eligible artifact, if any |

## Method identity

A manifest records digests of the prompts and of the source files listed in `METHODS` in `runtime/engine.py`. Audit, resume and fork reject a run whose search methods or Python environment differ, so audit a run with the version that created it. `storage.py` and `serialization.py` of PrismTrace are listed because replay depends on them. Its other modules only observe, so they are not. A changed `runtime/engine.py` alone can be approved with `resume --approve` on a paused run. Add any new module that affects search behavior to `METHODS`.
