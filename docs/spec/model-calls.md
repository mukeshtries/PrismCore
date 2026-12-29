# Model calls and token control

Follows Polyphonic Agents (arXiv 2612.30761), Sections 4 and A.3 and Appendix D and E. Where this file and the paper disagree, the paper wins.

## Profiles

| Profile | Scope |
|---|---|
| reference | K=3, L=2, fixed directions and both exchange schedules. Same configured model, high reasoning effort for every role, 24 h ceiling. Require an explicit live token budget. |
| solo | One worker with the task as its instruction, no direction generator or exchange. |
| offline | The demo. Scripted provider and deterministic clock. Can exercise any topology. No network or billable model calls. It alone sets a small budget: three rounds, 10,000 tokens, 10,000 evaluations and dispatch-order commits. |

Default CLI execution to offline. Keep live profile selection explicit. Do not shrink a reference run silently. No other profile carries a default budget or round count. A live run must state its reservation, maximum response, backoff, outage and call failure limit, and it must name a task. A scripted run takes the scripted provider's own values. Provide migration-off and round-based schedule switches for controlled comparisons.

## Roles

| Role | Kind | Input | Output |
|---|---|---|---|
| root, group | One tool-free call | Public task with its declared support files inlined, K and the assigned direction if any. Never a candidate, the initial artifact or a score | K directions with representation, construction and improvement |
| worker | Agent in a private workspace | Prompt with task and direction. Workspace with the starting candidate, its feedback, support files, the track's attempts and an optional reference. In a combination the prompt names the owner of each file | The edited artifact file, plus a final message with summary and change |
| receiver | Agent in a private workspace | Prompt with task, direction, metric and slots. Workspace with the track's best, one folder per offer, support files and the track's attempts | One decision per slot |

Only direction generation is tool-free. A worker never returns code in a message.

## Call boundaries

- Instantiate only the matching template in `src/prismcore/prompts/` and append the isolation instruction to every agent prompt. Keep task text stable.
- Build every role's request in one place, `Context.request` in `src/prismcore/workers/worker.py`, so every role gets the complete task. Agents get all support files in the workspace. Direction calls have no tools, so the support files listed in the task's `statement` are inlined in their prompt. A run with orchestrators whose task has support files and no `statement` fails before any model call.
- Build each record from the role's list of candidate fields. An unlisted field stays hidden.
- No artifact is inlined in a prompt. Each one is a file in the workspace, so neither prompt size nor a history window limits what a track can see.
- No per-round coordinator, critic, reflection, rewrite or summarization call. Derive context and bookkeeping in code. An agent invocation may contain many provider turns. Count every turn, tool context and billable retry in the usage ledger.
- Retry only a transient provider failure, with backoff, up to the limits in runtime.md. Charge usage even on failure. A call refused before generating a response costs nothing. A call that produced any message, command or file change was not refused: estimate its missing usage.

## Validation

Check structure only. Never reject on length, line count or wording.

| Role | Required | Otherwise |
|---|---|---|
| root, group | Exactly K directions, distinct, each with three nonempty text fields and nothing else | Unusable output stops with `invalid_direction`. Any other failure keeps the call: it is retried, or the run pauses. |
| receiver | One row per slot, each with a known slot and action, at most one combine, a nonempty note on the combine | Apply nothing and record a protocol error with the reason |
| worker | A readable artifact file within the task's size limit | Record a failed attempt whose summary is the exact reason |

A worker's summary and change are normalized, never required. The runtime owns actor, parent, score and usage metadata. Do not accept model-written overrides. The reason of a failed call is the CLI's own error message on one line, or without one the single stderr line that decided the class. Keep raw provider diagnostics, meaning the transcript and the rest of stderr, out of subsequent prompts.

## Provider contract

Build a deterministic scripted provider plus a noninteractive Codex CLI adapter. Both write the request's files into the call's directory and collect the artifact afterwards. A retry or a resume reuses the workspace in that directory and nothing else. The stand-in endpoint and the saved login share every setup step and differ only in the endpoint and the login itself. Validate supported flags and event fields against the installed CLI before live use. Never use a development session as a worker.

Codex runs each role in one of two ways.

| | Direction calls | Agent calls |
|---|---|---|
| Outer `sandbox-exec` | Yes. Only the Codex binary may execute | No. It would stop the agent's own commands |
| `--sandbox` | `read-only` | Not passed. It would override the profile |
| Command sandbox | Not applicable | Permission profile `track`, applied by Codex to each command |
| Shell and code mode | Disabled, with a pinned tool-free model entry | Enabled. Current models call the shell through code mode |
| Web search, subagents, memories, apps, plugins | Off | Off |
| Time limit | None in the adapter | None in the adapter. The run interrupts a call at its wall limit or `call_timeout` |

The `track` profile gives read access to `:minimal` and to the task's toolchain paths, write access to the workspace only, no network, and no access to `/tmp`. `CODEX_HOME` and the saved login sit beside the workspace, outside the profile, so agent commands cannot read them. The output schema sits there too. Project instruction files, rule files and bundled skills are not loaded.

Classify a failed call only from the CLI's own words: the last `error` or `turn.failed` event, or stderr when there is no such event. Never read the class from command output, agent messages, ids or usage. A status code counts only where the CLI states one, never as digits inside other text. When the CLI states a status or a dropped connection, the server's text after it does not change the class. An `error` event before a completed turn is a reconnection, not a failure. A finished turn is a success, or unusable output if it has no usable final message.

Before spending tokens, preflight both paths against a local probe that receives no prompt and no credential. The direction path must offer no tool. The agent path must offer the shell through code mode and nothing that reaches outside the workspace. Then preflight the same profile with `codex sandbox -P track`: a write inside the workspace succeeds, reads of `CODEX_HOME`, of the saved login and of `/tmp` fail, a loopback connection that succeeds outside fails inside, and the task's toolchain check command runs. Stop with a clear error otherwise. Refuse live mode when the requested isolation cannot be provided.

The adapter accepts a loopback stand-in endpoint in place of the model provider. It drives the real CLI through the same command line with no login, for tests.

## Preview and report

Before live execution, show topology, direction calls, planned rounds, possible exchange batches, budget and expected usage from measured per-role averages when available. Otherwise show counts and mark cost unknown. With unbounded rounds the worker count is unknown and the preview says so. For K=3 and L=2, four initial calls plus nine workers per full ordinary round. All eleven exchange times with nine active recipients add at most 99 receiver invocations total. A combination uses the next normal worker slot.

Expose totals by role and track, cache hits, unique evaluations, actual and estimated tokens, tokens per unique evaluated proposal, score versus cumulative usage, tool events by type and the access audit. Use the report to identify waste. Avoid any fixed savings claim.
