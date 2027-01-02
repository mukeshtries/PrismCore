# Usage guide

Use Python 3.11 or later on a POSIX system. Install both packages with `pip install -e .` and `pip install -e ./prismtrace`, and run these commands from the repository root. The package uses only the standard library. The built-in task runs in process. Tasks with their own evaluator, and live execution, require macOS with `/usr/bin/sandbox-exec`.

## Offline quick start

```sh
prismcore --help
prismcore run --help
python -m unittest discover -v
prismcore preview --tokens 1000000
prismcore run runs/demo-a --seed 17
prismcore run runs/demo-b --seed 17
prismcore audit runs/demo-a
prismcore audit runs/demo-b
prismcore report runs/demo-a
cmp runs/demo-a/report.json runs/demo-b/report.json
cat runs/demo-a/winner.txt
```

Use fresh output paths for each run. The supplied examples use the built-in deterministic provider. The CLI prints JSON, and a run creates a private directory with the report, winner, ordered events, independent evaluator journal and content-addressed blobs. The report includes ordered decisions, the score trace against cumulative tokens, token estimates, role and actor totals, cache hits, tool events by type, the access audit and winner ancestry. A null winner means the run produced no eligible solution or its evaluator changed during the run.

The demo minimizes mean Manhattan distance across three training targets. It starts at [0,0,0]. The scorer reports the signed coordinate errors and per-instance scores. The scripted provider edits the candidate file in its workspace with seeded coordinate updates, occasional harmful changes and reference transfers. The held-out target is evaluated independently after search. Search selection uses the training metric.

The audit verifies the hash chains, blob digests and evaluation identities, replays the state transitions, rebuilds each request and compares its prompt and workspace files with the recorded ones, and compares the report and winner file. It makes zero provider and evaluator calls. Run IDs and execution paths are outside the deterministic report. Keep the run directory private because it contains the task and evaluator records.

## Settings and budget

A run needs no profile. By default it has nine tracks (K=3, depth 2) and high effort. `--k` and `--depth` set another topology, and `--profile solo` runs one track, which has no directions and no exchange.

Only the token budget, `--tokens`, ends a run. Rounds that are already running finish, so a run can spend more than its budget, and the report shows the overrun. There is no limit on time, rounds, evaluations or cost. `--prices` adds the cost to the report: a JSON object with per-token prices for input, cached_input and output in one currency. Prices have no built-in defaults.

Without `--live` a run uses the fake model and makes no call. It then starts from 10,000 simulated tokens and commits in dispatch order, so two runs with one seed are identical. One scripted call advances the clock by one simulated second. Use `--completion-order` for a race test.

```sh
prismcore run runs/nine --tokens 20000
prismcore run runs/four --k 2 --depth 2 --tokens 20000
prismcore run runs/solo --profile solo --tokens 500
```

These settings tune the search. See [search behavior](spec/search.md#when-a-track-switches).

| Option | Default | Meaning |
|---|---|---|
| `--stall-rounds` | 2 | Weak explore rounds in a row before a track optimizes or is redirected |
| `--worth` | 4 | How many times better than the median a breakthrough is, and how many times worse a weak round |
| `--speculative-grace` | 2 | More rounds for a rewrite that has not beaten the track's best |
| `--speculative-edit-ratio` | 0.15 | The share of changed lines that makes a round a rewrite |
| `--combine-grace` | 1 | More rounds for a combination that has not beaten the track's best |
| `--explore-weight` | 1 | How strongly tracks with few rounds are preferred when agents are scarce |
| `--reward-decay` | 0.7 | How much earlier rounds count in a track's priority |

Use `--config` with a JSON object whose keys match the long option names with underscores. Options on the command line take precedence.

The preview shows the tracks, the calls before the first round and the budget. It cannot say how many rounds follow, because only the budget decides that. Cached input and reasoning are included in input and output respectively. The report splits reported, estimated and simulated tokens.

Admission reserves `--reserve` tokens per active call. Partial usage adds `--max-response` tokens. Missing usage, including a turn that counts no input tokens, uses the largest completed call of that role or the reservation. After `--min-samples` samples the estimator caps the estimate at twice the fastest observed role rate times duration, with reported usage as a floor. Missing usage never rejects a reply. A live run must set `--reserve`, `--max-response`, `--backoff`, `--outage` and `--call-failures`. A scripted run uses the scripted provider's own values, 256, 128, 0.05, 2 and 3.

A transient provider failure is retried with backoff in the same workspace and session. When no call has succeeded for `--outage` seconds, the run pauses. A usage limit or an authentication failure pauses it at once. A call that fails `--call-failures` times in a row while other calls succeed ends alone, and so does a call the provider rejects, for example for its context length: a worker's edited file is scored or the round is recorded as failed, and a receiver's batch is skipped. A rejected direction call pauses the run. The report's `held` list names every unfinished call and why it is held.

Results are committed in completion order, so a slow track never delays another. `--parallel` limits concurrent agent calls and defaults to one per track. `--evaluation-parallel` limits concurrent evaluations separately and defaults to 1. Evaluations are pinned to dedicated cores where the operating system has a CPU affinity interface. macOS has none, and the manifest and report then say `not pinned`.

The framework has no limit on tracks, K, depth, prompt size or artifact size. An artifact size limit, when there is one, belongs to the task.

## Rounds

A track runs one round at a time, and the harness drives each round step by step in one shared workspace and session. On every step, the harness asks for one small job, the agent does it and stops, and the harness scores the file with the real evaluator. Each new message starts with the previous step's score or error and whether it was kept or undone (including the last step of a previous round when that agent is next used). Every round still records one attempt with one result in the track's history.

| Kind | Agent | What the harness runs |
|---|---|---|
| `explore` | A fresh one | Step 1 builds one new idea (or the chosen combination, or the unfinished branch). If the score beats the version the round is measured against, the round ends. Otherwise the harness sends the score or error and asks to fix this same idea up to `explore_fixes` times (default 3) without undoing between fixes, then ends the round with the best-scoring version of the round |
| `optimize` | The one that made the track's best version, in a copy of its session | `optimize_steps` single-change steps (default 5). After each step, a better score is kept; an equal, worse or broken step is undone by restoring the exact last kept file. After step 5 the round ends with the last kept version |

`optimize_steps` (default 5) and `explore_fixes` (default 3) live in `Config` next to `stall_rounds` (settable via `--config`, with no CLI flags).

A track explores until `--stall-rounds` weak rounds in a row. If its best is then among the K best tracks it optimizes, as long as each optimize round improves that best. Otherwise, and after an optimize round without an improvement, it gets a new direction and explores again. A single track goes back to exploring.

However much an agent does inside one call, it counts as one step. Only the token budget ends a run.

## Workspaces

Every agent works in a fresh private directory. No candidate is inlined in a prompt. Direction calls have no workspace, so the support files a task lists in `statement` are inlined in theirs.

| Call | Workspace |
|---|---|
| Analysis | The initial candidate, the limits of its evaluator and the task's support files |
| Worker | The starting candidate at the task's artifact filename, the task's support files, `context/feedback.json` with that candidate's evaluation, and `context/attempts.jsonl` with every earlier attempt of the track, one line each. An explore round also has the analysis in `context/analysis.md` and, when it does not start from the track's previous attempt, that attempt in `context/last_attempt/` |
| Worker, unfinished branch | Also `context/track_best/`, the version that the branch has to beat |
| Worker, combine round | Also `reference/<artifact>`, `reference/record.json` and `reference/note.md`. The prompt says which file is OURS, the track's own best, which is OFFER, and which one to edit. When the reference is the offer, `reference/idea.patch` is the change to bring across |
| Receiver | `best/<artifact>` and `best/record.json`, one `offers/<slot>/` folder per offer with the candidate, its `record.json` and `idea.patch`, the exact change its round made, the task's support files, `context/attempts.jsonl`, and `context/combined.jsonl` with what each earlier combination of the track brought across and gained |
| Redirect | `stalled/` with the track's best, one `frontier/<slot>/` folder per stronger candidate of another track, the task's support files, `context/attempts.jsonl`, and `context/ideas.jsonl` with what worked anywhere in the run |

A receiver ignores an offer or combines it. An offer whose code its track has already seen never reaches it, and the report counts these as `repeated_offers`. At most half the tracks can build on the same original candidate. A track beyond that can still combine with it, but starts from its own best, and the report marks that decision `limited`.

The prompt of an explore round lists the line numbers of each part of the code, so that the worker need not read whole files.

The worker edits the artifact file in place and ends with a short message saying what it did. The file is read after each step ends and scored by the evaluator. A long or multi-line summary is normalized. A missing, unreadable or oversized artifact is recorded as a failed step with the exact reason, which the next step (or next round in `context/attempts.jsonl`) reads.

Tool use is normal and recorded with each reply. At the end of each segment the access audit lists every recorded command that named a path or URL outside its workspace or was denied by the sandbox, with the command as evidence. It is a report only. It reads command text, so it can list a path that was only mentioned and miss one that was computed.

The session of a worker, the CLI's own record of the conversation, is kept outside its workspace while it runs and is stored with its version. An optimize round goes on with a copy. Sessions hold everything the agent saw and did, so they make a run directory larger and as private as its task.

## Trace and stage files

`prismcore run` and `prismcore resume` record this as they work, with no extra option. It is an observation only: scores, budget, resume, fork and audit do not read it. If recording or reporting fails, the reason is printed once on stderr and the run continues.

The `trace` stream holds what the event log does not:

- **Code versions.** While a worker call runs, its workspace is read about ten times a second. Each changed text file is stored in full, and the final state always is. `.tmp`, `__pycache__`, binaries and links are skipped. A version that is replaced within about a tenth of a second can be missed, or a longer-lived one when the machine is slow or the workspace is large. A file found empty is stored only if it is still empty at the next look, because rewriting a file empties it first. A scratch file above 8 MiB is recorded with its size and without its content. The candidate has no limit.
- **Scoring.** The start and end time of each evaluation. A cached result is not scored again and has no times.

Each try of a call has its own number, starting at 1. A `content` digest names a file in `trace_blobs/`, which holds the text as a JSON string.

When a run ends or pauses, it writes these files to `<run>/prismtrace/`. After a kill, or to build them again, use `prismtrace report RUN`.

| File | Records |
|---|---|
| `directions` | One per attempt with the track's best so far. `tracks` has totals and the direction. `similarity` compares the bests of every two tracks at each exchange |
| `worker_rounds` | One per attempt: its `kind` (explore or optimize), parent, reference, score change, `gain`, `cost` and `progress` (weak, ordinary or breakthrough), lines changed, whether the artifact is the parent's or an earlier candidate's, and `steps` listing every step with its number, score, status and `kept` or `undone` |
| `worker_behaviour` | One per try: the `kind` of its round, `step`, `score`, `kept`/`undone`, commands, tool events, input and thinking tokens, versions, final state, and whether it was interrupted |
| `parent_selection` | One per round: the `kind` of its round, the parent, how often the track has used it, and rounds in a row without a gain. `parents` has totals |
| `exchanges` | One per offered slot: what caused the exchange (`trigger`: weak or breakthrough), own best, offer, action, the receiver's reason and note, whether the track was offered the same candidate before, and the score of the round that followed. `unserved` lists offers no receiver saw, and `dropped` counts those left out because the track had already seen the same code |
| `evaluator` | One per evaluation with its instance scores and times. `instances` has the range of each training instance. `noise` is the spread of the final repeats, null with fewer than two |
| `budget` | One per charged try, with totals by role and track and the tokens spent since the last improvement. `model_calls` lists the usage of each model call in the try, null when the agent reports only totals, as Codex and Claude Code do |

- `tokens` is the run's total at that moment. A fork starts again at zero. In `budget`, `segment` counts forks from 1 and the totals cover the last segment.
- A value that was not recorded is null. A try that was killed has null commands, because its transcript was lost.
- `input_tokens` includes cached input and `thinking_tokens` is part of the output. Both are what the provider reported, summed over the turns of the try, and null unless every turn reported them. A retried call has one record per try.
- `model_calls` leaves out a call that was cut off, because its usage was never reported. The try is still charged for it by estimate.
- `score_change` is the new score minus the parent's, so an improvement is negative when the metric is `min`. `gain` is positive for an improvement under either metric. `cost` is the tokens of the track since its previous round. `gain` and `progress` are null for a round without a score.
- Lines are compared as a set with counts. A moved line is not a change, and a one-line artifact shares either all of its lines or none. `lines_in_common` runs from 0 to 1.
- `events` is the length of the event log the file was built from.

## Pause, resume and fork

```sh
prismcore run runs/long --tokens 1000000
```

While that command is active, use a second terminal in the same directory.

```sh
prismcore pause runs/long
```

Ctrl-C in the first terminal asks for the same pause. Once the first process has exited, resume the same run. The original provider, task and search identity must match. Pass `--task` again for a task with its own evaluator. A live resume requires `--live` again. Provider, runtime, effort or coordination changes at a paused boundary require a recorded reason via `--approve`. A changed environment, evaluator or search method is rejected.

```sh
prismcore resume runs/long
prismcore audit runs/long
prismcore fork runs/demo-a runs/branch --tokens 4000
prismcore resume runs/branch
prismcore audit runs/branch
```

Pause closes admission and interrupts active agents after `--grace` seconds, with the commands they started. The default is 0 for a live run and one second for a scripted run. Admitted evaluations settle. A half-finished file is not scored as that step's result. A run with an unfinished call or an open multi-step round always ends as paused, and resume continues at the same step in the same workspace and session, preserves pending combinations and reconciles durable evaluation IDs. An interrupted call is charged from its real elapsed time. An evaluation interrupted before its result was recorded has a charged infrastructure failure. A fork requires a clean boundary with no open wake, open round or pairing. It copies the prefix, starts a fresh budget and records inherited totals separately.

## New task

```sh
prismcore run runs/squared --task examples/task.json --profile solo --tokens 500
prismcore audit runs/squared
```

A task file is a JSON object.

| Field | Meaning |
|---|---|
| `public` | The task statement every agent sees |
| `initial` | The starting candidate |
| `artifact` | The candidate's filename in a workspace |
| `artifact_bytes` | Optional size limit for a candidate |
| `support` | Optional public files placed in every worker and receiver workspace, keyed by relative path |
| `statement` | The names of the support files that belong to the task statement. Direction calls get their text in the prompt. Required, possibly as `[]`, for a task with support files in a run with several tracks. List what is needed to understand the problem, not test or checking scripts |
| `metric` | `min` or `max` |
| `training`, `heldout` | Instances. Held-out instances never reach an agent |
| `repeats` | Independent final scoring repeats |
| `evaluator` | Optional. Omit it for the built-in integer-vector scorer |

`public`, `initial` and each support file may be text or `{"file": "path"}`. Paths are relative to the task file. Strings may use `${NAME}` environment variables, so a task can point at a local checkout without copying it. `PYTHON` and `PYTHON_PREFIX` default to the running interpreter.

The evaluator object defines how candidates are scored.

| Field | Meaning |
|---|---|
| `entry` | The command that starts the trusted driver |
| `files` | The evaluator's files, name to source path. Their digests are recorded and checked at every segment end |
| `toolchain` | Read-only paths a candidate process and an agent's commands may use, such as a Python or compiler prefix |
| `check` | A command that must run inside the agent sandbox before a live run starts |
| `limits` | `time`, `cpu` and `memory` per instance, in seconds and bytes |

The driver reads one JSON object from stdin with `artifact`, `name`, `instances`, `limits`, `sandbox` and `work`. It prints one object with `status`, the aggregate `score` and `feedback`, a list with a `status`, `score` and `feedback` for each instance. The driver computes the score and follows the task's own rule. A failed instance may carry a number, so a task can score it 0 and still take the mean, or assign a penalty. Statuses are ok, wrong_answer, timeout, memory, crash, invalid_output and infrastructure.

Candidates are untrusted. A driver that executes one must do it through the launcher in `sandbox`:

```
<sandbox...> --root <fresh directory> --report <file> -- <command...>
```

Two options go before `--root`: `--read PATH` opens one more path for reading, and `--stdin FILE` hands the child one file on its standard input without showing it the path.

The child runs in that directory with no network and no access outside it except the toolchain. The launcher enforces the task's limits and writes a report with `status`, times, peak memory and how memory was limited. `examples/squared.py` treats the candidate as inert data and declares no limits. `examples/kernel`, `examples/frontiercs` and `examples/frontieror` run candidate code. See their READMEs.

Only the public task text, support files and training feedback reach an agent. The scripted optimizer understands feedback objects with an errors vector. For other representations inject a provider through `Run` or use a live backend.

## Explicit live execution

`--harness` picks the agent: `codex`, the default, `claude` or `cursor`. Everything in this section up to [Claude Code](#claude-code) is about Codex, and the required options are the same for all three.

Every model call of an agent repeats thousands of tokens of its own instructions, most of them cached. PrismCore keeps the number of these calls down, for all three agents. The prompt shows the small files of the workspace, up to 8,000 characters in all, and asks the agent to open any others together. The files stay in the workspace as well, and the agent keeps all its tools.

Live execution uses the saved ChatGPT subscription login from Codex CLI. Run `codex login status` and confirm it reports `Logged in using ChatGPT`. The adapter requires macOS sandbox-exec, file-based Codex authentication and a model in the local Codex catalog. Use an explicit task, an explicit model, a token budget, a reservation, a maximum response, a retry backoff, an outage limit and a failure limit per call. A live run without `--task` is refused before any call. The following commands use shell variables supplied by the operator. Preview is offline.

```sh
codex login status
prismcore preview --live --model "$SEARCH_MODEL" --tokens "$SEARCH_TOKENS" \
  --reserve "$CALL_RESERVE" --max-response "$MAX_RESPONSE" --backoff "$CALL_BACKOFF" --outage "$CALL_OUTAGE" \
  --call-failures "$CALL_FAILURES"
prismcore run runs/live --live --task "$SEARCH_TASK" --model "$SEARCH_MODEL" \
  --tokens "$SEARCH_TOKENS" --reserve "$CALL_RESERVE" --max-response "$MAX_RESPONSE" \
  --backoff "$CALL_BACKOFF" --outage "$CALL_OUTAGE" --call-failures "$CALL_FAILURES"
```

For a small live check, use a fresh output path, the solo profile and a small token budget. The budget is checked only when a call starts, so the run ends after the call that reaches it.

```sh
prismcore run runs/live-smoke --live --task "$SEARCH_TASK" --profile solo --model "$SEARCH_MODEL" \
  --effort low --tokens "$SMALL_BUDGET" --reserve "$CALL_RESERVE" --max-response "$MAX_RESPONSE" \
  --backoff "$CALL_BACKOFF" --outage "$CALL_OUTAGE" --call-failures "$CALL_FAILURES"
prismcore audit runs/live-smoke
```

Each call uses a fresh workspace, and each try of a call a new CLI home beside it. A worker's session is the only part of that home that is kept. Only the CLI reads the saved login. The adapter checks login status in that environment and forces ChatGPT authentication. The child environment excludes API keys and external token overrides.

Direction calls are tool-free. They run inside an outer sandbox that lets only the Codex binary execute, with the shell disabled and a pinned tool-free model entry.

Worker and receiver calls are agents. They run without the outer sandbox and without `--sandbox`. Codex sandboxes each of their commands with the `track` permission profile: read access to the platform minimum and the task's toolchain, write access to the workspace only, no `/tmp` and no network. Code mode stays enabled because current models call the shell through it. Web search, subagents, memories, apps and plugins are off. Repository instruction files, rule files and bundled skills are not loaded.

Before any token is spent, the preflight inspects the tools each path offers on a loopback-only probe with no credentials or task data. It then runs `codex sandbox -P track` with the same profile and checks that a write inside the workspace works, that the CLI home, the saved login and `/tmp` cannot be read, that a loopback connection fails, and that the task's `check` command runs. Any failure stops the run with the reason.

The adapter makes zero automatic retries, turns off the ones that Codex makes on its own, and has no time limit. So `--backoff`, `--outage` and `--call-failures` decide about every retry. The run retries only a transient failure. Tool calls, commands and file changes are recorded and are never errors. Unknown event types are logged. The report counts input plus output once, with cached input and reasoning recorded as subsets.

The preflight of Codex and of Claude Code also tries `python3`, `cc`, `c++`, `g++` and `make` inside the sandbox. macOS has placeholders for them that cannot run there. The prompt names the ones that fail, so that no call is spent on trying them. Put what a task needs for its checks in its `toolchain`.

### Claude Code

`--harness claude` runs every role with Claude Code. It needs macOS, a full model name such as `claude-sonnet-5-6`, and the login of a Claude subscription:

```sh
claude auth status                       # shows "authMethod": "claude.ai" and your plan, else: claude auth login
prismcore run runs/live --live --harness claude --task "$SEARCH_TASK" --model "$SEARCH_MODEL" \
  --tokens "$SEARCH_TOKENS" --reserve "$CALL_RESERVE" --max-response "$MAX_RESPONSE" \
  --backoff "$CALL_BACKOFF" --outage "$CALL_OUTAGE" --call-failures "$CALL_FAILURES"
```

If you already use Claude Code with a subscription, there is nothing to set up. To use a token instead, run `claude setup-token` and set `CLAUDE_CODE_OAUTH_TOKEN`. It then comes before the saved login.

API billing is never used. `ANTHROPIC_API_KEY` is not passed on, and a login through an API key, the Claude Console or another cloud is refused. Before every call, `claude auth status` must report a subscription. This calls no model. It cannot tell whether a token still works: a token that the service refuses pauses the run at its first call. Whether Claude bills extra usage after the plan's limit is a setting of your account, so turn that off there if you want no extra cost.

Your settings, memory files, skills and plugins are never used. Direction calls get no tools. Agents get the shell and the file tools, and no web search or subagents. Claude Code sandboxes each command: it can read the workspace, the operating system and the task's toolchain, write the workspace, and reach no network. Commands cannot read the login.

The run decides about retries, as for Codex: an outage, a limit, a refused login or a lost connection is one request per try. One exception is built into Claude Code. When the service rejects a request as invalid, it sends simpler forms of it, at most three more. Rejected requests cost nothing.

Before any token is spent, the preflight runs the same command line against a local server that tries to break these rules, including a search of the keychain for the login, and it runs the task's `check` command. Any failure stops the run with the reason.

### Cursor

`--harness cursor` runs every role with the Cursor CLI on a Cursor subscription. It needs macOS and a CLI of December 2026 or later. Log in once, in a home that only PrismCore uses:

```sh
cursor-agent --version                   # 2026.12 or later, else install it from https://cursor.com/install
mkdir -p ~/.prismcore/cursor
HOME=~/.prismcore/cursor AGENT_CLI_CREDENTIAL_STORE=file cursor-agent login
prismcore run runs/live --live --harness cursor --task "$SEARCH_TASK" --model "$SEARCH_MODEL" \
  --tokens "$SEARCH_TOKENS" --reserve "$CALL_RESERVE" --max-response "$MAX_RESPONSE" \
  --backoff "$CALL_BACKOFF" --outage "$CALL_OUTAGE" --call-failures "$CALL_FAILURES"
```

Check the version first. An old CLI can fail to update without a message, and it does not save a login in this folder. Cursor's installer also replaces an existing `agent` command.

`cursor-agent models` lists the models. PrismCore adds the effort, as in `name[effort=high]`. If the CLI answers "Cannot use this model", pass its full form, for example `--model 'name[context=1m,effort=high,fast=false]'`. A name that already ends in the effort, or that has brackets, is passed as it is.

API keys are never used, even when one is in the environment. A call that reaches the plan's limit is held, like any other usage limit. Whether Cursor then bills on-demand usage is a setting of your account, so turn that off on Cursor's billing page if you want no extra cost.

The `budget` file of a run lists every model call with its tokens.

The login home belongs to PrismCore. It writes its own `hooks.json` there, and it replaces the folder of skills that Cursor downloads, `skills-cursor`, with an empty file, which keeps them out of every prompt. Your own `~/.cursor` is never changed, and PrismCore refuses to use it as the login home.

The preflight checks the same rules as for Claude Code, and that the account has Cursor's sandbox read limit. Limits that come from the CLI:

- Cursor's servers choose the tools a model is offered. Web tools, MCP and subagents are refused when they are used. A file listing may still show names outside the workspace, never contents. The CLI also obeys an older request type that fetches a URL if Cursor's servers send one.
- The CLI repeats a failed request a few times by itself before PrismCore sees the failure. Tokens of those repeats are counted only if the CLI reports them.
- The CLI cannot enforce the form of an answer. An answer without the required JSON counts as unusable output.
