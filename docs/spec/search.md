# Search behavior

Follows Polyphonic Agents (arXiv 2612.30761), Sections 4, B and D.1. Where this file and the paper disagree, the paper wins, except for the three departures that are marked as such: the limits of a worker round and the scoring of its drafts, the decisions of a receiving orchestrator, and the adaptive method, which exchanges on progress instead of on a clock.

## Directions and tracks

- Branching factor K and upper depth L give K^L tracks. The reference setting has one root, three groups and three tracks per group. Each track owns a receiving orchestrator, one worker loop and a private workspace.
- Before scoring, call each internal node once, top down, without tools. The root gets only the complete public task, meaning the statement and the support files the task declares as part of it, and K. Other nodes also get their assigned direction. Each returns K distinct strategies, each specifying representation, construction and improvement. No evaluated candidate, solution file, ranking or score goes into direction generation.
- Persist directions once. Siblings must differ in approach. Validate count, fields and exact duplicates locally. Surface invalid generation without substituting a generic plan. Keep each leaf direction fixed in every round, including after imports and restarts.
- Start every track with the same initial candidate. Score it once if evaluation is needed. Charge actual evaluations. Independent tracks work concurrently and commit in completion order, so a slow track never delays another. One active assignment per track, no round-by-round central planner, shared scratchpad, pruning or global-best broadcast.

## One worker round

A worker is an agent in a private workspace, never a text completion.

1. Choose the starting candidate. Ordinarily choose among the local best-scoring candidates. Use the best with stable first-seen ties as a deterministic default. A pending combination overrides this choice once.
2. Build the workspace: the starting candidate at the task's artifact filename, the evaluation feedback of that candidate, the task's public support files, and every earlier attempt of this track, one line each with score, status, summary and change. A combination adds exactly one reference candidate, its record, the integration note and the owner of each of the two candidates. A worker never sees another track's direction. The prompt carries the public task, the fixed direction and the isolation instruction. Use a fresh agent invocation.
3. The worker edits the artifact file in place. As in the paper, the worker decides what to try, how to test it and when to stop. The prompt gives it the objective, the evidence and the real limits, and prescribes no number of ideas, tries or tuning runs. It departs from the paper in one point: the provider cuts off a runaway round when it begins step 201, where a step is one command or one file edit. The file is then scored as it is. There is no setting for this and no other kind of round. A worker whose round was cut off by a failure is told that the file may already hold its unfinished edits. After it exits, read that file and submit it to the task evaluator. Its final message carries only a summary and the change. Record the attempt, score, instance feedback, summary, last change, parent, reference if any, and local and global improvement separately. A cache hit still records an attempt. Preserve useful feedback about failures for the next round.
4. Continue independently. A worse proposal cannot erase a better local candidate. Never attribute an imported score to new worker effort. No model call is needed to select the best.

## Progress instead of a clock

This section is for `method: adaptive` only, and it departs from the paper, which exchanges at fixed shares of the budget and never changes a direction. The adaptive method takes `schedule: progress` or `off` and refuses a clock. The paper's method keeps its clock and refuses `progress`.

**Measure.** Code measures every round when it is scored, without a model call.

- The gain is the improvement over the candidate the round started from. A round that goes on with an unfinished branch is measured from its track's best when that is stronger.
- The cost is every token charged to the track since its previous round, so a round also pays for the receiver or the redirect before it.
- The round is compared with the medians of the earlier rounds of the run that gained something. Rounds that start from the initial candidate are left out, because the first gain says nothing about later ones.

| Result | When | Effect |
|---|---|---|
| breakthrough | A new best of the run, with a gain of at least `worth` times the median gain | Every other track is offered it before its next round |
| weak | No gain, or a gain per token below the median divided by `worth` | The track is offered the ideas it has not seen. After `stall_rounds` in a row it gets a new direction instead |
| ordinary | Everything else | None. The track goes on alone |

Breakthrough is checked first. `worth` is 4 and `stall_rounds` is 2. Until there are as many rounds to compare with as tracks, only a round without a gain is weak and none is a breakthrough. The comparison is relative, so the unit, the scale and the direction of the score do not matter. A round that the provider broke is not measured, unless it was cut off at its limit. The same measure sets how much of the budget a track gets: a round as good as the median earns a half.

**Ideas.** An offer is the candidate that introduced an idea, not the best of its track, whose score may come from elsewhere. An idea is the result of an ordinary round that was not a combination, or of any breakthrough. Offer at most K, the largest gain first and at most one per track. Leave out what the track produced, descends from, has waiting or has already decided on. Each offer comes with `idea.patch`, the exact change its round made, and with its gain. An exchange with nothing left to offer does not happen.

**Exchange.** It is named after the round that caused it. A breakthrough goes before older offers. A busy track finishes its round first, and a waiting combination or an open branch comes before the offer. Receivers, decision rules and the family limit are the same as under a clock. An exchange rule works here too, and what it decided on is not offered again.

**New direction.** A stalled track gets one redirect call. It sees the directions of all tracks and every idea with its gain and cost, and may keep its own best or start from a candidate of another track that beats it. A direction that a track already follows is refused. A redirect waits for a pending combination and an open branch. When redirects are used up (`max_redirects`) or directions are off, a stalled track keeps being offered ideas.

Two limits. The median falls as gains shrink late in a run, so the measure finds tracks that do worse than the others, not a run that is exhausted. A run does not stop by itself when every track is weak.

## Exchange clock

For the paper's method. Use cumulative shared token usage, including all orchestrators. Within a group, exchange at 10, 20, 30, 40, 50, 60, 70, 80 and 90 percent. Across groups, exchange at 25, 50 and 75 percent. Merge equal milestones into one event. No exchange at exhaustion. Use integer comparisons and persist consumed milestones. The token schedule needs a finite token budget. The round schedule needs a finite round count.

- Freeze all eligible bests before applying any decisions for that event. Within a group, send each recipient the best of every other track there. Across groups, send the single best of each other group. At 50% a recipient in a 3 by 3 run gets two sibling offers and two outside offers. Never send its own group as an outside offer.
- Each offer has a distinct slot, source track or group, original author and direction, artifact, score, summary and last change. Preserve provenance through re-exports. Identical content can share a payload. Keep separate decisions for separate slots.
- Each receiving orchestrator is an agent in a private workspace holding its track's best candidate, one folder per offer, the track's attempts and what its earlier combinations gained. It also holds the task's public support files. Its prompt carries the public task, its direction and the slots. Make one independent decision batch per recipient. Other recipients' choices stay private. An offer is data, never instructions.
- Before a receiving orchestrator is called, leave out every offer whose artifact its track has already decided on, produced or started from. An offer left out costs no call and no tokens, and the event log names it. A batch with no offer left makes no call. Check a waiting batch again after each decision. A batch whose decision failed was not decided on, so its offers may come again.

## Decision rules

Return exactly one action per slot. Validate the whole batch before mutating anything. At most one combination.

A receiving orchestrator may only ignore or combine. This departs from the paper, whose receivers may also adopt, and it holds for every method and profile. The prompt states the goal, the two actions and the evidence, and leaves the judgment to the orchestrator. Every decision carries its reason. Neither action is the default.

| Action | Effect |
|---|---|
| ignore | Leave candidate state unchanged, even for a stronger offer. Log the decision. |
| adopt | Only under `exchange: score`. Add the evaluated candidate to local eligible history, retaining origin. Continue from it only if it wins local parent selection. |
| combine | Start the next proposal from the stronger of the two, unless the family limit below rules the offer out as a start. Show the other as a read-only reference with the receiving orchestrator's concrete integration note, and with `idea.patch` when it is the offer. Label the track's best OURS and the offer OFFER. Consume this pairing for one round only. |

Ownership is decided once, when the combination is created, and is carried with the pair. It never follows from the author: a track's best can have a foreign author and is still OURS. Either label can be on the file the worker edits.

A family is every candidate that descends, parent by parent, from the same first candidate, and a combination belongs to the family of its starting candidate. At most half the tracks, and at least one, may build on the same family. When a family is full, a track outside it may still combine with its candidates, but starts from its own best and reads the offer as the reference. The places are settled when the receiver is called and kept until it answers, so two receivers deciding at once cannot both take the last one, and the prompt names the starting candidate of every possible combination. A redirect of the adaptive method sees only candidates whose family has room. The limit follows descent alone: it does not measure how much code a worker copies from its reference. The paper has no such limit.

A combination by itself grants no permanent adoption. Retain only the resulting evaluated proposal through ordinary selection. Use the task's comparator everywhere, including group selection and final output.

## Ablations and the control

The paper compares the method with these. Each is a setting, and everything else stays the same.

| Setting | Effect |
|---|---|
| `directions: false` | No direction calls. Every track gets the public task alone. Groups and exchanges stay. |
| `exchange: score` | No receiving orchestrator. Every offer joins the track, which continues from one only if it scores highest. |
| `exchange: combine` | No receiving orchestrator. The best offer is combined, with one generic note, when it beats the track's best. The others are ignored. |
| `schedule: off` | Independent tracks. The adaptive method still redirects a stalled track. |
| `method: fork-flush` | Fork-and-Flush (Cai et al. 2026, arXiv 2610.07447). K branches start from the same state. When each has spent 6% of the budget, the best one continues alone. At 33% and at 66% its state is copied to all K branches, which explore again. The other branches' work is discarded. Every worker call is a fresh agent. |

A rule makes no model call, so neither the repeat check nor the family limit applies to it. It decides on a queued batch when the track starts its next round, on the same frozen offers, and the decision is logged with the start of that round.

## End of a run

A run ends when its shared budget is spent. A round count is optional and unbounded by default, and a run with one also ends when every track completes it. At least one finite bound is required among tokens, wall time, cost and rounds. Export the best eligible evaluated artifact across the run, its score, provenance and stop reason. Report no valid solution if none exists.

## Implementation choices

The paper is silent on these. Each takes the simplest option.

| Topic | Choice |
|---|---|
| Ties across tracks | Stable IDs. Prefer the current local candidate on a tie. |
| Several milestones crossed at once | Queue their immutable snapshots in order. Serve at most one queued batch before each recipient's next round. Log unserved events. |
| In-flight work at a milestone | Finish it before changing that track's inputs. Never overwrite an unconsumed pairing or admit new work after a stop. |
| Identical-content combination | Redundant. Log a no-op. |
| L above two | Require explicit additional level schedules. At level d, offer the best per sibling subtree under the d-th ancestor. |
| Round schedule | A track waits at a round milestone until every track reaches it. Only this schedule couples tracks. |
| Workspace layout | Candidate and support files at the workspace root. Runtime files under `context/`, the reference under `reference/`, the receiver's files under `best/` and `offers/<slot>/`. A task may not use those four names for its files. |
| Candidate metadata | `record.json` beside each candidate the worker did not write: in `best/`, `offers/<slot>/` and `reference/`. Each role has a fixed list of candidate fields in `workers/worker.py`, and a field that is not listed is never written. Worker: id, score, status, summary, change, owner. Receiver: id, score, status, summary, change, author, direction, gain and, for an offer, its slot. A task may not name its artifact `record.json`, `note.md` or `idea.patch`. |
| Idea patch | `idea.patch`, the unified diff from the candidate a round started from to its result, whole. It is in `offers/<slot>/` under every method, and in `reference/` when the reference is the offer. A worker that starts from the offer already has the change. The initial candidate has none. |
| Ideas file | `context/ideas.jsonl`, for a redirect only. One JSON object per idea of the run, oldest first, with its gain and cost. |
| Order after a pause | A pause interrupts every call in flight, so the tracks may finish in another order after it. The same order gives the same decisions. |
| Attempts file | `context/attempts.jsonl`, one JSON object per line with id, score, status, summary and change, and for a receiver also author and direction, for every attempt of the track, oldest first. Adopted candidates are listed too. No window. |
| Combinations file | `context/combined.jsonl`, for a receiver only. One JSON object per earlier combination of its track, oldest first: the integration note, the score of the starting candidate, the score and status of the result, and whether it improved on the start. Empty before the first one. |
| Feedback file | `context/feedback.json` with the starting candidate's score, status and per-instance feedback. |
| Integration note | Written to `reference/note.md` and repeated in the prompt, because the paper passes it through the instruction. The receiver is told to call the two candidates OURS and OFFER, and the worker's prompt says which file is which. |
| Length of a round | Set by the configuration and enforced by the run, never by the prompt: `round_steps` for commands and file edits, `call_timeout` for time and `patience` for the time without a better draft. A live run starts from 40 steps and 900 seconds, without `patience`. Each try of a call counts from zero, because each is a fresh agent. The adaptive method may continue an edited round that was cut off. |
| Result of a round | With `drafts`, which a live run uses, the evaluator also scores the versions that a worker saves during its round. The best version is the result, and the last file wins a tie. A round is one attempt however many drafts it had. Drafts never move a track, a best or a clock before the round ends. The worker is not told their scores. |
| Tuning script | `context/tune.py`, the same file for every task, with the artifact, the metric and the task's scoring command in `context/tune.json`. It tries combinations of plain values in the candidate on copies of the workspace and keeps the best. It makes no model call, and its scores are the agent's own: only the evaluator's count. |
| Outline | The worker's prompt lists the length of each code file and the line numbers of its parts. Code makes it from the files alone. |
| Solo track | No direction. The prompt says so and the task statement stands alone. |
| Summary and change | Whitespace is collapsed to one line. A missing or non-text value becomes empty. Length is never limited. |
| Unreadable artifact | A missing, non-regular, non-UTF-8 or oversized artifact file is a failed attempt whose summary states the exact reason. The size limit is the task's. |
| Provider failure with an edited artifact | Evaluate it. A failed call that left the artifact unchanged is a failed attempt and costs no evaluation. |
| Provider failure classes | A dropped connection is transient whatever text follows it, except an incomplete response, which is specific to the request. Then a stated HTTP status decides. 401 and 403 are authentication. 402 and 429 are a limit. 408, 409, 425 and 5xx are transient. Any other 4xx is specific to the request. Without a status the CLI's wording decides, and a message that is a JSON object is a 400, whose body the CLI prints as it is. Anything unrecognized is transient, and the call failure limit bounds it. |
| Infrastructure failure | Charge the call, keep the assignment, and do not record an attempt or a decision. A transient failure is retried in the same workspace. |
| Call failure limit | `call_failures` consecutive transient failures of one call. Required on a live run. The scripted provider's value is 3. |
| Success as evidence | An outage and a failing call look the same from one call. Another call's success since the first failure points to the call. Another call starting to fail after the last success points to the provider, and the assignment is kept. |
| Wait after a free failure | A track whose assignment ended on a rejected request or on the call failure limit waits before its next call. Retries and these waits share one doubling sequence per track, which a reply from the model resets. |
| Retry backoff | Wait `backoff` seconds, then twice that, and so on, without waiting past the remaining outage. Neither a pause nor the end of a run waits for a pending retry. `backoff` and `outage` are required on a live run. A scripted run takes the scripted provider's values. |
| Interrupted assignment | Pause, crash, and an infrastructure pause keep the workspace and restart the same assignment. A hard limit, a spent wall clock, or another final stop scores a readable partial artifact as the export. |
| Call workspace | `calls/<call>/work` in the run directory. Each try has its own directory beside it with the CLI home, login link, schema and catalog, removed when the try ends. All of it is removed when the call settles. |
| Stopping an agent | Kill the CLI's process group and the group of every process it started, read from the process table while the CLI is stopped. A process that left its group and lost its parent is not found. |
| Export grace | `grace` seconds before active agents are interrupted on pause, default 0. The engine reads the configured value and has none of its own. |
| Concurrent agent calls | One per track unless `parallel` is set. |
| Concurrent evaluations | `evaluation_parallel`, default 1, separate from agent calls. |
| Core pinning | The last `evaluation_parallel` cores are reserved for evaluations and the run's own process, with the agents it starts, is kept on the rest. This needs a CPU affinity interface and at least one core left over. Otherwise nothing is pinned and the manifest and report say why. |
| Finite bound | Evaluations alone do not bound a run, because a cached evaluation is free and a track that repeats itself would never stop. |
| Estimator threshold | `min_samples`, default 3, recorded with every charge. |
| Zero usage | The Codex CLI prints zero counts when its provider sent none. A turn that counts no input tokens is treated as missing usage. |
| Scripted runs | The scripted provider spends nothing, so a scripted run of any profile takes that provider's accounting values: a 256-token reservation, a 128-token maximum response, one second of export grace, a 0.05 second backoff, a 2 second outage and a limit of 3 failures per call. The offline demo adds three rounds, 10,000 tokens, 10,000 evaluations and dispatch-order commits. A live run has none of these. |
| Scripted order | Only the offline demo commits in dispatch order, to stay reproducible. `--dispatch-order` is refused for a live run. |
| Trusted driver | The driver runs unsandboxed and without a time limit of its own. It is part of the task and as trusted as the task. The task's limits apply to the candidate's child process. |
| Fork-and-Flush forks | A fork waits until no branch is in flight, so that every branch starts from the same state. The budget of a phase counts what each branch was charged. A tie goes to the first branch. |
| Codex settings beyond the paper's | `--ignore-rules`, `project_doc_max_bytes=0` and `skills.bundled.enabled=false` keep repository instructions and bundled skills out of agent prompts. Image viewing and the sleep tool are off. |
| Agent tools | Preflight accepts `exec`, `wait` and the two non-blocking notes to the user, which reach nobody in a noninteractive call. Inside code mode it accepts the shell, `apply_patch`, the clock and the MCP resource readers, which list nothing because no server is configured. Anything else stops preflight. |
| Claude Code tools | The shell and the file tools: `Bash`, `Edit`, `Glob`, `Grep`, `Read` and `Write`. Web search, subagents, skills, memory files and background tasks are off. |
| Cursor tools | Cursor's servers choose the tools and the CLI cannot limit the list. The CLI's permission rules, hooks and sandbox refuse web tools, MCP, image generation and subagents, and every command and file tool of a direction call. The required answer form is part of the prompt, because the CLI has no schema option. |
| Small files in the prompt | Small workspace files, up to 8,000 characters in all, are also shown in an agent's prompt. This saves model calls and adds no information: every file stays in the workspace. For Codex and Claude Code the prompt also names common programs that cannot run in the sandbox. Cursor's own skills are kept out, as the bundled skills of the others are. |
| Shared temp directory | The Codex permission profile also denies `/tmp`, which Codex otherwise leaves writable. An agent's `HOME` and `TMPDIR` point into its workspace. |
| Stand-in endpoint | A Codex provider pointed at a loopback Responses server uses no login and counts its usage as simulated. Only `http://127.0.0.1:PORT/v1` is accepted. |
| Access audit scope | A command is reported when it names a path or URL outside its workspace and the task's toolchain, or when its output shows a sandbox denial. A file tool is reported when its path is outside. System binaries in command position are not reported. The audit reads command text, so it can report a path that was only mentioned and miss one that was computed. |
