# Running the search

Use Python 3.11 or later on a POSIX system. Run these commands from the directory containing this file, AGENTS.md and BUILD.md. The package uses the standard library. The built-in task runs in process. The external checker example and its isolation tests require macOS with /usr/bin/sandbox-exec.

## Offline quick start

```sh
python3 -m searchkit --help
python3 -m searchkit run --help
python3 -m unittest discover -v
python3 -m searchkit preview --profile reference --rounds 12
python3 -m searchkit run runs/demo-a --seed 17
python3 -m searchkit run runs/demo-b --seed 17
python3 -m searchkit audit runs/demo-a
python3 -m searchkit audit runs/demo-b
python3 -m searchkit report runs/demo-a
cmp runs/demo-a/report.json runs/demo-b/report.json
cat runs/demo-a/winner.txt
```

Use fresh output paths for each run. The supplied examples use the built-in deterministic provider. The CLI prints JSON, and a run creates a private directory with the report, winner, ordered events, independent evaluator journal and content-addressed blobs. The report includes ordered decisions, the score trace against cumulative tokens, token estimates, role and actor totals, cache hits and winner ancestry. A null winner means the run produced no eligible solution or failed an isolation check.

The demo minimizes mean Manhattan distance across three training targets. It starts at [0,0,0]. The checker reports the signed coordinate errors and per-instance scores. The scripted provider uses seeded coordinate updates, occasional harmful changes and reference transfers. The held-out target is evaluated independently after search. Search selection uses the training metric.

The audit verifies the hash chains, blob digests and evaluation identities, replays the state transitions, reconstructs each prompt and view, and compares the report and winner file. It makes zero provider and evaluator calls. Run IDs and execution paths are outside the deterministic report. Keep the run directory private because it contains the task and evaluator records.

## Profiles and budgets

- Offline defaults to K=3, depth 2, three rounds per track, seed 17, nine concurrent assignments, six history entries, 10,000 simulated tokens and 10,000 instance checks. One scripted call advances the clock by one simulated second. Completion is committed in dispatch order. Use --completion-order for a race test.
- Reference fixes K=3, depth 2 and high effort. The startup needs one root and three group calls. A full ordinary round uses nine workers. The eleven milestones can trigger 99 receiver calls when enough rounds remain. The 50% event has 36 slots in nine batches. A combination consumes the next normal proposal.
- Lean fixes K=2, depth 2, defaults to two history entries and uses exact parent-bound edits when possible. Solo uses one track with the public task as its instruction. Neither solo nor lean needs a live provider.
- Token schedules use shared charged tokens, including estimates and all coordinators. The default within-group interval is 10% and the outside interval is 25%. The scheduler merges coincident events and freezes offers before any receiver acts. Each track can serve one queued event per following round. Unserved milestones appear in the report.
- Use --schedule off to disable migration. Use --schedule rounds for intervals of four and eight completed rounds. Round schedules synchronize only at configured milestones. Levels count upward from the leaf, and depths above two require explicit schedules for every additional level.
- Use --config with a JSON object whose keys match the long option names with underscores. CLI flags take precedence. Use --levels with a JSON object mapping levels to milestone lists.

```sh
python3 -m searchkit run runs/solo --profile solo --rounds 3
python3 -m searchkit run runs/lean --profile lean --schedule rounds --levels '{"1":[1,2],"2":[2]}'
python3 -m searchkit run runs/deep --k 2 --depth 3 --levels '{"3":[50]}'
python3 -m searchkit preview --measured runs/demo-a
```

The preview reports planned invocations and the upper bound on exchange batches. The receiver count accounts for rounds available to use those batches. Without matching measured role averages, usage is unknown. --prices accepts a JSON object with per-token prices for input, cached_input and output in one currency. --cost sets a limit in that currency. Prices have no built-in defaults. Cached input and reasoning are included in input and output respectively. The report splits reported, estimated and simulated tokens.

The wall ceiling is 86,400 seconds. Default admission reserves 256 tokens per active call. Partial usage adds a configured maximum response of 128 tokens. Missing usage uses the largest completed role call or the reservation. After three samples the estimator caps the estimate at twice the fastest observed role rate times duration, with reported usage as a floor. Set --reserve and --max-response for the intended provider. Reservations do not advance migration clocks.

A soft limit prevents new assignments while admitted calls settle. --hard signals active providers and blocks new proposals on exhaustion. An opaque call can overshoot before it reports usage. Each assignment is one proposal with a default 4,096-token allowance checked after evaluation. The evaluator admits each uncached batch atomically against the instance limit. Final repeats use the same evaluation budget. A final score can be null when the budget runs out.

The local limits are 256 tracks, 256 concurrent jobs, K up to 64, depth up to eight, 65,536 bytes per artifact and 65,536 UTF-8 bytes per rendered prompt by default. An oversized prompt stops with its measured size. Artifacts are inline, deduplicated within each view and identified by local IDs. Each provider invocation receives a fresh copy of the authorized view. The CLI adapter uses a fresh temporary directory per call.

## Pause, resume and fork

```sh
python3 -m searchkit run runs/long --rounds 200 --tokens 1000000
```

While that command is active, use a second terminal in the same directory.

```sh
python3 -m searchkit pause runs/long
```

Once the first process has exited, resume the same run. The original provider, task and search identity must match. Pass --task again for an external checker. A live resume requires --live again. Provider, runtime, effort or coordination changes at a paused boundary require a recorded reason via --approve. A changed environment, evaluator or search method is rejected.

```sh
python3 -m searchkit resume runs/long
python3 -m searchkit audit runs/long
python3 -m searchkit fork runs/demo-a runs/branch --rounds 5 --tokens 4000 --schedule off
python3 -m searchkit resume runs/branch
python3 -m searchkit audit runs/branch
```

Pause closes admission and gives active providers a quarter-second export window before cancellation. Admitted evaluations settle. Resume preserves pending combinations and reconciles durable evaluation IDs. A checker interrupted before its result was recorded has a charged infrastructure failure. A fork requires a clean boundary with no open wake or pairing. It copies the prefix, starts a fresh budget and records inherited totals separately. Rounds are absolute per-track totals. A round schedule on a fork starts from the recorded offset.

## New task

```sh
python3 -m searchkit run runs/squared --task examples/task.json --profile solo
python3 -m searchkit audit runs/squared
```

Copy examples/task.json and examples/squared.py to create a task. The JSON fields are public, initial artifact text, metric (min or max), training instances, optional heldout instances, repeats and optional checker path relative to the JSON file. Omitting checker selects the built-in integer-vector scorer. All vectors must have equal width from 1 to 128 and values from -99 through 99. Maximization uses negative distance.

The example checker reads a JSON object with artifact and instances from stdin. It emits one object on stdout with status, aggregate score and feedback. Provide a row with status, score and feedback for each instance. Successful scores are finite numbers. Failure scores are null. Preserve the task's checker, aggregation and penalties. Only public task text and training feedback enter model views. The scripted optimizer understands feedback objects with an errors vector. For other representations inject a provider through Run or choose a compatible live backend.

External checkers are trusted Python source. Treat candidate text as inert data, as the example does with JSON parsing. The adapter isolates the checker with a fresh directory, restricted file access, no network or process spawning, two CPU seconds, three wall seconds by default, 32 file descriptors, 1 MiB input and file size limits, and a 64 KiB checker source limit. It verifies the checker digest and flags unexpected files or processes. This distribution supports data-only tasks. Executable candidates and timing-sensitive benchmarks require a dedicated isolated executor and core allocation outside this adapter.

## Explicit live execution

Live execution uses the saved ChatGPT subscription login from Codex CLI. Run `codex login status` and confirm it reports `Logged in using ChatGPT`. The adapter requires macOS sandbox-exec, file-based Codex authentication and a model in the local Codex catalog. Use a named profile, an explicit model and a token budget. The following commands use shell variables supplied by the operator. Preview is offline.

```sh
codex login status
python3 -m searchkit preview --live --profile reference --model "$SEARCH_MODEL" --tokens "$SEARCH_TOKENS"
python3 -m searchkit run runs/live --live --profile reference --model "$SEARCH_MODEL" --tokens "$SEARCH_TOKENS"
```

For a single live worker call, use a fresh output path and run the solo profile for one round.

```sh
python3 -m searchkit run runs/live-smoke --live --profile solo --rounds 1 --model "$SEARCH_MODEL" --effort low --tokens "$SEARCH_TOKENS"
python3 -m searchkit audit runs/live-smoke
```

Each invocation uses a fresh workspace, separate CLI home and read-only access to the saved login. The adapter checks login status in that environment and forces ChatGPT authentication. The child environment excludes API keys and external token overrides.

The adapter disables shell_tool, web search, integrations and delegation. It pins a private copy of the selected model metadata with direct tool routing and command execution disabled. The CLI may report unified_exec enabled. The offline preflight inspects the actual tool declarations on a loopback-only stand-in with no credentials or task data. It rejects executable tools and tests that the Plan-only question is unavailable in Default mode.

The live call uses an ephemeral read-only Codex session, role-specific JSON schema and JSONL usage. Unexpected tool events invalidate the run. The adapter allows 300 seconds per process and makes zero automatic retries. The report counts input plus output once, with cached input and reasoning recorded as subsets.
