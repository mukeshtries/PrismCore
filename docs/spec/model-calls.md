# Model calls and token control

What each role is given and must return, and how the agent CLIs are driven.

## Configuration

A run needs no profile. It has nine tracks with K=3 and L=2, and any other topology by its settings. `solo` is the only profile: one track with the task as its instruction.

Without `--live` a run uses the scripted provider, makes no network or model call, and takes that provider's own values. A live run must name a task and a model, and state its token budget, reservation, maximum response, backoff, outage and call failure limit. Never fill one of them in silently. No setting turns a part of the search off.

## Roles

| Role | Kind | Input | Output |
|---|---|---|---|
| root, group | One tool-free call | Public task with its declared support files inlined, K and the assigned direction if any. Never a candidate, the initial artifact or a score | K directions with representation, construction and improvement |
| recon | Agent in a private workspace | Prompt with task and metric. Workspace with the initial candidate, its limits and support files | An analysis: bottlenecks, opportunities and a brief |
| worker, explore round | Fresh agent in a private workspace, continued for fix steps in the same workspace and session | Step 1: prompt with task, metric, direction, the idea if already chosen, and an outline; workspace with starting candidate, feedback, support files, analysis, track attempts and optional reference/patch. Follow-up fix steps: opening line with last step's score or error and kept status, updated `context/feedback.json`, and instruction to fix this same idea and stop | The edited artifact file, plus a final message with summary and change |
| worker, optimize round | The agent that made the version, in a copy of its session and a shared workspace across all steps | Step 1: opening line with last step's result from the round that made the version, prompt with task, metric, version and official score; workspace with that version, feedback, support files and track attempts. Follow-up steps: opening line with last step's score or error and kept/undone status, exact last kept file restored on undo, updated `context/feedback.json`, and instruction to make one small change and stop | The same |
| receiver | Agent in a private workspace | Prompt with task, direction, metric, slots and the starting candidate of each possible combination. Workspace with the track's best, one folder per offer with the exact patch and its gain, support files, the track's attempts and what its earlier combinations gained | One decision per slot, ignore or combine |
| redirect | Agent in a private workspace | Prompt with task, metric, the stalled direction and those of all other tracks. Workspace with the track's best, the stronger candidates of other tracks, support files, the track's attempts and every idea of the run with its gain and cost | A diagnosis, a new direction and a seed |

Only direction generation is tool-free. A worker never returns code in a message.

## Call boundaries

- A prompt states the objective, the evidence and the real constraints, and names nothing specific to one benchmark. `explore.md` and `optimize.md` ask for one step only: build one idea or make one small change, then stop and say what was done. Counting, scoring, keeping, undoing and deciding when a round ends belong to the harness, never the prompt. Correctness and isolation are always required.
- Instantiate only the matching template in `src/prismcore/prompts/` and append the isolation instruction to every agent prompt. Keep task text stable.
- Build every role's request in one place, `Context.request` in `src/prismcore/workers/worker.py`, so every role gets the complete task. Agents get all support files in the workspace. Direction calls have no tools, so the support files listed in the task's `statement` are inlined in their prompt. A run with several tracks whose task has support files and no `statement` fails before any model call.
- Build each record from the role's list of candidate fields. An unlisted field stays hidden.
- No artifact is inlined in a prompt. Each one is a file in the workspace, so neither prompt size nor a history window limits what a track can see.
- Every step of an agent sends its whole conversation again, so the cost of a round grows with its steps times its context. Save context, not thinking: give a worker an outline instead of whole files, and tell it what its output costs.
- No per-round coordinator, critic, reflection, rewrite or summarization call. Derive context and bookkeeping in code. An agent invocation may contain many provider turns. Count every turn, tool context and billable retry in the usage ledger.
- Retry only a transient provider failure, with backoff, up to the limits in runtime.md. Charge usage even on failure. A call refused before generating a response costs nothing. A call that produced any message, command or file change was not refused: estimate its missing usage.

## Validation

Check structure only. Never reject on length, line count or wording.

| Role | Required | Otherwise |
|---|---|---|
| root, group | Exactly K directions, distinct, each with three nonempty text fields and nothing else | Unusable output stops with `invalid_direction`. Any other failure keeps the call: it is retried, or the run pauses. |
| receiver | One row per slot, each with a known slot and action, at most one combine, a nonempty note on the combine | Apply nothing and record a protocol error with the reason |
| recon | Three nonempty text fields and nothing else | Go on without an analysis |
| redirect | A diagnosis, a direction with three nonempty text fields that no track follows, and a listed seed or `self` | Keep the direction, log the reason and count the redirect |
| worker | A readable artifact file within the task's size limit | Record a failed attempt whose summary is the exact reason |

A worker's summary and change are normalized, never required. The runtime owns actor, parent, score and usage metadata. Do not accept model-written overrides. The reason of a failed call is the CLI's own error message on one line, or without one the single stderr line that decided the class. Keep raw provider diagnostics, meaning the transcript and the rest of stderr, out of subsequent prompts.

## Provider contract

Build a deterministic scripted provider plus noninteractive adapters for Codex CLI and Claude Code, and for the Cursor CLI. All write the request's files into the call's directory and collect the artifact afterwards. A retry or a resume reuses the workspace and the session in that directory and nothing else. The flags for sessions are in the table below. The stand-in endpoint and the saved login share every setup step and differ only in the endpoint and the login itself. Validate supported flags and event fields against the installed CLI before live use. Never use a development session as a worker.

Every model call repeats the CLI's own long instructions, so save the calls that only open small files. After the request's prompt, show an agent the small files of its workspace, smallest first, whole files only, up to 8,000 characters. Read them from the workspace when the try starts, because an earlier try may have edited them, and never through a link. They also stay in the workspace, and the agent keeps every tool. Direction calls get the prompt alone.

For Codex and Claude Code, preflight also tries common programs inside the sandbox, and the prompt names those that do not run. Never open the sandbox further for them, and never ask an agent to check less. Claude Code names dozens of its own configuration files in every model call, so their directory has a short path. Commands can neither read nor write it.

The run decides about every retry, so turn off those of the CLI. For Codex, set `request_max_retries` and `stream_max_retries` to 0. It refuses them on its built-in provider, so define one with the service of a ChatGPT plan, which takes no API key. For Claude Code, set `CLAUDE_CODE_MAX_RETRIES` to 0 and disable its fallback to a request without streaming. It still answers a rejected request with up to three simpler forms of it, which cost nothing. The Cursor CLI has no such setting.

A worker's session is saved and can be continued. Every other call leaves none.

| CLI | Linked session folder | To go on with a session | Calls without a session |
|---|---|---|---|
| Codex | `$CODEX_HOME/sessions` | `exec … resume ID -`. The id ends the name of the session's file | `--ephemeral` |
| Claude Code | `$CLAUDE_CONFIG_DIR/projects` | `--resume ID`. The id is the name of the session's file | `--no-session-persistence` |
| Cursor | `$CURSOR_CONFIG_DIR/chats` | `--resume ID`. The chat must be in a folder named after the MD5 of the workspace's path, so that folder is renamed for each try | The configuration folder is removed after the try |

Codex runs each role in one of two ways.

| | Direction calls | Agent calls |
|---|---|---|
| Outer `sandbox-exec` | Yes. Only the Codex binary may execute | No. It would stop the agent's own commands |
| `--sandbox` | `read-only` | Not passed. It would override the profile |
| Command sandbox | Not applicable | Permission profile `track`, applied by Codex to each command |
| Shell and code mode | Disabled, with a pinned tool-free model entry | Enabled. Current models call the shell through code mode |
| Web search, subagents, memories, apps, plugins | Off | Off |
| Time limit | None | None. Only a pause or a broken evaluator interrupts a call |

The `track` profile gives read access to `:minimal` and to the task's toolchain paths, write access to the workspace only, no network, and no access to `/tmp`. `CODEX_HOME` and the saved login sit beside the workspace, outside the profile, so agent commands cannot read them. The output schema sits there too. Project instruction files, rule files and bundled skills are not loaded.

Claude Code runs both roles with the same command line. `harness: claude` selects it.

| | Direction calls | Agent calls |
|---|---|---|
| Tools | None | The shell and the file tools |
| Command sandbox | Not applicable | Claude Code's own, applied to each command, with no unsandboxed fallback |
| File tools | Not applicable | Restricted mode keeps them in the workspace |
| Reads | Not applicable | The workspace, the operating system and the task's toolchain |
| Writes and network | Not applicable | The workspace only, and no network |
| Login | The saved subscription login, or a subscription token | The same. A command cannot read it |

The login is `CLAUDE_CODE_OAUTH_TOKEN`, which `claude setup-token` prints, or else the one that `claude auth login` saved. Only the CLI reads the saved login: never read or copy it. Each try asks `claude auth status` first and requires a subscription. Never pass `ANTHROPIC_API_KEY` to a live call, and refuse a login that bills an API. The CLI needs the user's home to find the saved login, but its configuration directory is new for each try, which leaves the user's own settings, memory files and plugins out. A command gets the workspace as its home. The model must be a full name, because an alias can change its meaning during a study. The final answer uses `--json-schema`. Tokens written to the prompt cache count as ordinary input, because the price table has no entry for them.

The Cursor CLI also runs both roles with one command line. `harness: cursor` selects it.

| | Direction calls | Agent calls |
|---|---|---|
| Tools | Refused: permission rules deny commands and file tools, and the CLI runs in ask mode | The shell and the file tools |
| Command sandbox | Not applicable | The CLI's own, applied to each command, with `readBoundary: workspace` |
| File tools | Not applicable | The CLI keeps them in the workspace. Deny rules close the shared temporary folders |
| Reads | Not applicable | The workspace, the operating system and the task's toolchain |
| Writes and network | Not applicable | The workspace only, and no network |
| Login | The saved subscription login | The same. A command cannot read it |

The login is the one that `cursor-agent login` saves in a home used for nothing else, `~/.prismcore/cursor`. No API key is used: none is passed on, and a saved one is refused. The user's own rules, skills, hooks and MCP servers stay out, because they belong to another home. The CLI also reads instruction files from every directory above its workspace. So a workspace moves to `~/.prismcore/calls` while a call runs and comes back when the call ends. A link marks its place, and the next try recovers the files of a process that was killed. Preflight refuses an instruction file above that folder.

The CLI follows its read limit only when Cursor has switched it on for the account. Preflight therefore loads the account's switches, without calling a model, and proves with them that a command cannot read a private file. Every call starts with the same switches. Never use `--force`: it turns the sandbox off without a message.

Keep out the skills that the CLI downloads into its home, and refuse the user's own `~/.cursor` as that home.

Input is the sum of the CLI's uncached, cache read and cache write counts. Record each model call on its own when the counts add up to the CLI's total, and otherwise the total alone. The charge is the same. An interrupted call is charged for each model call that the CLI reported, and for one more with at least the last prompt. Classify a failure only from the error code or the error line that the CLI prints.

Classify a failed Codex call only from the CLI's own words: the last `error` or `turn.failed` event, or stderr when there is no such event. Never read the class from command output, agent messages, ids or usage. A status code counts only where the CLI states one, never as digits inside other text. When the CLI states a status or a dropped connection, the server's text after it does not change the class. An `error` event before a completed turn is a reconnection, not a failure. A finished turn is a success, or unusable output if it has no usable final message.

Before spending tokens, preflight both paths against a local probe that receives no prompt and no credential. The direction path must offer no tool. The agent path must offer the shell through code mode and nothing that reaches outside the workspace. Then preflight the same profile with `codex sandbox -P track`: a write inside the workspace succeeds, reads of `CODEX_HOME`, of the saved login and of `/tmp` fail, a loopback connection that succeeds outside fails inside, and the task's toolchain check command runs. Stop with a clear error otherwise.

For Claude Code, run the exact command line of both roles against a local server that plays a model breaking the rules. It tries to read a private file with the shell and with the file tool, to list and write the shared temporary directory, to write outside the workspace, to read the login from the environment and the keychain, and to reach the server directly and through the sandbox's proxy. Each must fail. A write inside the workspace and the task's toolchain check must work. Also compare the offered tools, the model and the effort with the requested ones.

For Cursor, do the same against a local stand-in service, which also asks for web tools and subagents and requests the instruction files the CLI would send. Each must be refused or empty. The offered tools cannot be compared, because the service and not the CLI chooses them.

Refuse live mode when the requested isolation cannot be provided.

Each adapter accepts a loopback stand-in endpoint in place of the model provider. It drives the real CLI through the same command line with no login, for tests.

## Preview and report

Before live execution, show the topology, the calls before the first round and the token budget. The budget decides how many rounds follow, and the scores decide the exchanges, so their numbers are unknown. With K=3 and L=2 there are five calls before the first round: the analysis, one root and three groups. A combination uses the next normal round.

Expose the kind of each round, totals by role and track, cache hits, unique evaluations, actual and estimated tokens, tokens per unique evaluated proposal, score versus cumulative usage, tool events by type and the access audit. Use the report to identify waste. Avoid any fixed savings claim.
