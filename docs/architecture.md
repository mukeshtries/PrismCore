# Architecture

## Package layout

| Module | Responsibility |
|---|---|
| `cli` | Argument parsing, task loading and provider selection |
| `config` | Validated configuration |
| `orchestration.search` | Candidates, tracks, the direction tree, decisions and parent selection |
| `orchestration.policy` | What a round was worth, and what follows: exploring, optimizing, redirects, exchanges, priorities and grace branches |
| `orchestration.planning` | What `preview` shows |
| `workers.protocol` | Structural validation of directions and decisions, and output schemas |
| `workers.worker` | Builds each request: the prompt and workspace files of every role and of both kinds of round |
| `workers.outline` | Lists the parts of code files and their line numbers for the worker's prompt |
| `providers.base` | The `Request` and `Reply` contract, writing a workspace, collecting the artifact, and saving and reopening a session |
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
| `prompts/` | Prompt templates, one per role and one for each kind of round, and the isolation instruction |

PrismTrace is a separate package in `prismtrace/`. PrismCore imports it, never the reverse.

| Module | Responsibility |
|---|---|
| `prismtrace.storage` | Append-only, hash-linked logs and content-addressed blobs |
| `prismtrace.serialization` | Canonical JSON and digests |
| `prismtrace.trace` | The `trace` stream and its contents |
| `prismtrace.capture` | Watches worker workspaces and times evaluations during a run. Never raises into the run |
| `prismtrace.stages` | Builds the stage files from a run directory alone |
| `prismtrace.cli` | `prismtrace report` |

Search policy does not depend on providers, evaluation or storage. Providers receive one private request and never hold a run or evaluator handle. Framework code holds no task-specific limit: limits come from the task or the run configuration.

## Run lifecycle

1. `Run` writes a manifest with the configuration, task and identity digests.
2. One agent analyses the task. Tool-free direction calls then assign one direction to each track. The initial artifact is scored once.
3. The engine admits work against the token budget. The policy says what each idle track does next: explore, optimize, look at offers or get a new direction.
4. For a round, `State` drives the worker one step at a time in one shared workspace and session (`calls/<home>`). For an optimize round step 1 copies the saved session of the agent that made the track's best version. On each step the agent edits the artifact file in place and stops, the provider reads the file and session back, and the evaluator scores the file on its own pool. Each next message begins with the previous step's score or error and whether it was kept or undone. In an optimize round, the harness keeps better versions, restores the last kept file otherwise, and ends after `optimize_steps` steps. In an explore round, the harness ends immediately if the step beats the round's base, otherwise asks to fix the same idea up to `explore_fixes` times without undoing between fixes, and keeps the best-scoring version of the round. When the round ends, it becomes one attempt in the track's history and the session is stored with the candidate.
   A weak round or a breakthrough causes an exchange. The offers are the candidates that introduced an idea. Each receiver is an agent whose workspace holds its track's best and one folder per offer, and it decides before the track's next explore round.
5. Results are committed as they complete, so one slow track does not delay the others.
6. A call that fails for infrastructure reasons is held and retried at the same step. The run ends when the token budget is spent or on an error, and pauses while a call is held or a round is still open between steps. Unless paused, the winner is scored on held-out instances when the task provides them, otherwise on the training instances.

Every step passes through `State` and is logged with its effect. A call's start event records its prompt digest and its file manifest as blob digests. Replay repeats the same transitions from the log, rebuilds every request and compares the effects, so an audit makes no provider or evaluator calls.

Each segment ends with two checks. The access audit lists recorded commands that reached outside their workspace. It is a report and changes nothing. The evaluator's files are compared with their recorded digests, and a mismatch is the only thing that invalidates results.

Replay, resume, fork and audit read `events`, `journal` and `blobs/` only. The trace has its own directory for contents, so nothing that happens to it can affect them.

## Run directory

| Path | Contents |
|---|---|
| `events` | Ordered, hash-linked state transitions |
| `journal` | Independent evaluator ledger |
| `blobs/` | Prompts, workspace files, replies with their tool events, sessions, artifacts and results by digest |
| `calls/` | The workspace and the session of each unfinished call or open round |
| `trace` | Hash-linked record of code versions and scoring times |
| `trace_blobs/` | The contents that `trace` refers to, by digest |
| `prismtrace/` | One JSON file per search stage |
| `report.json` | Deterministic run report |
| `winner.txt` | Best eligible artifact, if any |

## Method identity

A manifest records digests of the prompts and of the source files listed in `METHODS` in `runtime/engine.py`. Audit, resume and fork reject a run whose search methods or Python environment differ, so audit a run with the version that created it. `storage.py` and `serialization.py` of PrismTrace are listed because replay depends on them. Its other modules only observe, so they are not. A changed `runtime/engine.py` alone can be approved with `resume --approve` on a paused run. Add any new module that affects search behavior to `METHODS`.
