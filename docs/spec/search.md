# Search behavior

Several tracks improve one candidate. Each track follows its own direction, and a trusted evaluator scores every round. A track explores one idea per round, optimizes its best version when exploring stops paying, and takes a new direction when optimizing stops paying too. What a round gained for its tokens decides when tracks share ideas.

## Before the first round

- Branching factor K and depth L give K^L tracks. The default is K=3 and L=2: one root, three groups and nine tracks. Solo has one track, without a direction, an exchange or a redirect.
- First, one agent studies the task and its initial candidate and writes an analysis. Every later call gets it. An analysis that cannot be used is left out.
- Then call each internal node of the tree once, top down, without tools. The root gets the public task, the analysis and K. Other nodes also get their assigned direction. Each returns K distinct strategies, each with representation, construction and improvement. No evaluated candidate, ranking or score goes into direction generation.
- Persist directions once. Validate count, fields and exact duplicates locally. Surface invalid generation without substituting a generic plan. Only a redirect changes a direction later.
- Start every track with the same initial candidate, scored once. Tracks work concurrently and commit in completion order, so a slow track never delays another. Each has at most one assignment at a time. There is no central planner, shared scratchpad or pruning.

## A round

A round is made of steps driven by the harness, all in one shared agent session and workspace, and ends as one attempt with one result in the track's history. It is an explore round or an optimize round, and every record of it says which.

- On each step, the harness asks for one small job, the agent edits the artifact file in place and stops, and the harness scores the file with the real evaluator.
- However much the agent does inside one call, it counts as one step.
- Each new message starts with the result of the last step: its score or error, and whether it was kept or undone. The last step of a round is reported when that agent is next used, even if that is in a later round.
- A file that a crashed agent had edited is scored as that step.
- If a call is rejected or keeps failing, the round ends with what was kept and the normal switching rules decide what comes next.
- A worse result never replaces the track's best. A cache hit still records the step. Never count an imported score as the track's own work.
- The session of every worker is saved with its version. See [runtime](runtime.md#sessions).

### Explore

A fresh agent is asked to build one new idea along its track's direction, clearly different from the earlier attempts, then stop and say what it did. Never start a second idea, though it may name one in its final message.

- If the evaluator score beats the version this round is measured against, the harness ends the round.
- Otherwise, the harness sends the score or error and asks the agent to fix this same idea, up to `explore_fixes` times (default 3 in `Config`), without undoing between fixes. Then the harness ends the round.
- The result of the round is its best-scoring version.

Sometimes the idea is already chosen, and follows the same steps:

- In a combination round it is to combine the two candidates.
- In an unfinished branch it is to continue that branch. A round that rewrote much of the file without beating the track's best opens a branch of `speculative_grace` more rounds, and a combination that did not beat it one of `combine_grace`. The branch ends when it beats the best, when its rounds are used up, or when a round changes nothing. The track then returns to its best.

### Optimize

The agent that made the track's best version goes on in a copy of its session, so it remembers its work.

- The harness asks for one small change `optimize_steps` times (default 5 in `Config`).
- After each step: a better score is kept; an equal, worse or broken step is undone by restoring the exact last kept file before the next step.
- After the final step the harness ends the round. The result is the last kept version.

Two optimize rounds never run on the same version at the same time.

## When a track switches

Every track starts with explore rounds.

1. Count the weak explore rounds in a row. After `stall_rounds` of them, and once an open branch or a waiting combination is finished, the track stops exploring.
2. If its best is among the K best tracks, it runs an optimize round. Otherwise it is redirected. Tracks are ranked by the score of their best, and the first name wins a tie.
3. An optimize round that improves the track's best is followed by another one, without a new look at the ranking. After one that does not, whatever the reason, the track is redirected.
4. After a redirect the track explores again and counts from zero.

With one track there is no redirect. It goes back to exploring.

A track that should optimize is redirected instead when another track is optimizing the same version, or when the version has no saved session, as the initial candidate. A single track then explores.

Offers from other tracks wait while a track optimizes. They also wait for the redirect after it, because a stalled track gets its new direction first.

## What a round was worth

Code measures every round when it is scored, without a model call.

- The gain is the improvement over the candidate the round started from. A round that goes on with an unfinished branch is measured from its track's best when that is stronger.
- The cost is every token charged to the track since its previous round, so a round also pays for the receiver or the redirect before it.
- The round is compared with the medians of the earlier rounds of the run that gained something. Rounds that start from the initial candidate are left out, because the first gain says nothing about later ones.

| Result | When | Effect |
|---|---|---|
| breakthrough | A new best of the run, with a gain of at least `worth` times the median gain | Every other track is offered it |
| weak | No gain, or a gain per token below the median divided by `worth` | After an explore round, the track is offered the ideas it has not seen, unless it has stalled |
| ordinary | Everything else | None. The track goes on alone |

Breakthrough is checked first. `worth` is 4 and `stall_rounds` is 2. Until there are as many rounds to compare with as tracks, only a round without a gain is weak and none is a breakthrough. The comparison is relative, so the unit, the scale and the direction of the score do not matter. A round that the provider broke is not measured. The same measure sets which track runs first when there are fewer agents than tracks.

The median falls as gains shrink late in a run, so the measure finds tracks that do worse than the others, not a run that is exhausted. A run does not stop by itself when every track is weak.

## Exchange

**Ideas.** An offer is the candidate that introduced an idea, not the best of its track, whose score may come from elsewhere. An idea is the result of an ordinary round that was not a combination, or of any breakthrough. Offer at most K, the largest gain first and at most one per track. Leave out what the track produced, descends from, has waiting or has already decided on. Each offer comes with `idea.patch`, the exact change its round made, and with its gain. An exchange with nothing left to offer does not happen.

**Order.** An exchange is named after the round that caused it. A breakthrough goes before older offers. A busy track finishes its round first. A waiting combination and an open branch come before the offer, and a track takes at most one batch before each round.

**Receiver.** One agent per track decides on its offers, in a private workspace with the track's best candidate, one folder per offer, the track's attempts and what its earlier combinations gained. Other tracks' choices stay private. Offers are frozen when they are made. Before the call, leave out every offer whose artifact the track has already decided on, produced or started from. An offer left out costs no call, and the event log names it. A batch whose decision failed was not decided on, so its offers may come again.

Return exactly one action per slot, each with its reason, and at most one combination. Validate the whole batch before changing anything. Neither action is the default.

| Action | Effect |
|---|---|
| ignore | Leave the track unchanged, even for a stronger offer. Log the decision. |
| combine | The next explore round combines the two candidates, once. It starts from the stronger one, unless the family limit rules the offer out as a start. The other is a read-only reference with the receiver's note, and with `idea.patch` when it is the offer. The track's best is labelled OURS and the offer OFFER. |

Ownership is decided when the combination is created and carried with the pair. It never follows from the author: a track's best can have a foreign author and is still OURS. Either label can be on the file the worker edits. Only the scored result of the round can become the track's best.

**Family limit.** A family is every candidate that descends, parent by parent, from the same first candidate. A combination belongs to the family of its starting candidate. At most half the tracks, and at least one, may build on the same family. When a family is full, a track outside it may still combine with its candidates, but starts from its own best. The places are settled when the receiver is called and kept until it answers, so two receivers cannot both take the last one, and the prompt names the starting candidate of every possible combination. A redirect sees only candidates whose family has room. The limit follows descent alone: it does not measure how much code a worker copies from its reference.

## Redirect

One agent call gives a stalled track a new direction. It sees the directions of all tracks and every idea of the run with its gain and cost. The track may keep its own best or start from a candidate of another track that beats it. If it later optimizes that candidate, it goes on with the session of the agent that made it. A direction that a track already follows is refused: the track then keeps its direction and explores again.

## End of a run

Only the token budget ends a run. Rounds already running finish and are scored. A usage limit, a refused login or an outage pauses the run, and resume goes on with it. Export the best eligible candidate of the run, its score, provenance and stop reason. Report no valid solution if none exists.

## Implementation choices

| Topic | Choice |
|---|---|
| Ties | Keep the version that was there first. Across tracks the stable name decides. |
| In-flight work at an exchange | Finish it before changing that track's inputs. Never overwrite a waiting combination. |
| Identical-content combination | Redundant. Log a no-op. |
| Workspace layout | Candidate and support files at the workspace root. Runtime files under `context/`, the reference under `reference/`, the receiver's files under `best/` and `offers/<slot>/`. A task may not use those four names for its files. |
| Candidate metadata | `record.json` beside each candidate the worker did not write: in `best/`, `offers/<slot>/` and `reference/`. Each role has a fixed list of candidate fields in `workers/worker.py`, and a field that is not listed is never written. Worker: id, kind, score, status, summary, change, owner. Receiver: id, kind, score, status, summary, change, author, direction, gain and, for an offer, its slot. A task may not name its artifact `record.json`, `note.md` or `idea.patch`. |
| Idea patch | `idea.patch`, the unified diff from the candidate a round started from to its result, whole. It is in `offers/<slot>/`, and in `reference/` when the reference is the offer. A worker that starts from the offer already has the change. The initial candidate has none. |
| Last attempt | `context/last_attempt/` in an explore round: the track's previous attempt with its record and diff, when the round does not start from it. |
| Best version in a branch | `context/track_best/` in a round that goes on with an unfinished branch. |
| Analysis file | `context/analysis.md` in explore rounds, receivers and redirects. An optimizing agent read it in its first round. |
| Ideas file | `context/ideas.jsonl`, for a redirect only. One JSON object per idea of the run, oldest first, with its gain and cost. |
| Order after a pause | A pause interrupts every call in flight, so the tracks may finish in another order after it. The same order gives the same decisions. |
| Attempts file | `context/attempts.jsonl`, one JSON object per line with id, kind, score, status, summary and change, and for a receiver also author and direction, for every attempt of the track, oldest first. A candidate taken over in a redirect is listed too. No window. |
| Combinations file | `context/combined.jsonl`, for a receiver only. One JSON object per earlier combination of its track, oldest first: the integration note, the score of the starting candidate, the score and status of the result, and whether it improved on the start. Empty before the first one. |
| Feedback file | `context/feedback.json` with the starting candidate's score, status and per-instance feedback. |
| Integration note | Written to `reference/note.md` and repeated in the prompt of the round. The receiver is told to call the two candidates OURS and OFFER, and the worker's prompt says which file is which. |
| Outline | The prompt of an explore round lists the length of each code file and the line numbers of its parts. Code makes it from the files alone. |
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
| Interrupted assignment | A pause, a crash and an infrastructure pause keep the workspace and the session, and resume continues at the same step. A final stop by an error scores a readable partial artifact as that step's export. |
| Call workspace | `calls/<home>/work` in the run directory, shared across all steps of a worker round. Each try has its own directory beside it with the CLI home, login link, schema and catalog, removed when the try ends. All of it is removed when the round finishes. |
| Stopping an agent | Kill the CLI's process group and the group of every process it started, read from the process table while the CLI is stopped. A process that left its group and lost its parent is not found. |
| Export grace | `grace` seconds before active agents are interrupted on pause, default 0. The engine reads the configured value and has none of its own. |
| Concurrent agent calls | One per track unless `parallel` is set. |
| Concurrent evaluations | `evaluation_parallel`, default 1, separate from agent calls. |
| Core pinning | The last `evaluation_parallel` cores are reserved for evaluations and the run's own process, with the agents it starts, is kept on the rest. This needs a CPU affinity interface and at least one core left over. Otherwise nothing is pinned and the manifest and report say why. |
| Estimator threshold | `min_samples`, default 3, recorded with every charge. |
| Zero usage | The Codex CLI prints zero counts when its provider sent none. A turn that counts no input tokens is treated as missing usage. |
| Scripted runs | The scripted provider spends nothing, so a scripted run takes that provider's accounting values: a 256-token reservation, a 128-token maximum response, one second of export grace, a 0.05 second backoff, a 2 second outage, a limit of 3 failures per call, a budget of 10,000 tokens and dispatch-order commits. A live run has none of these. |
| Scripted order | A scripted run commits in dispatch order, to stay reproducible. `--completion-order` turns that off. `--dispatch-order` is refused for a live run. |
| Trusted driver | The driver runs unsandboxed and without a time limit of its own. It is part of the task and as trusted as the task. The task's limits apply to the candidate's child process. |
| Codex settings | `--ignore-rules`, `project_doc_max_bytes=0` and `skills.bundled.enabled=false` keep repository instructions and bundled skills out of agent prompts. Image viewing and the sleep tool are off. |
| Agent tools | Preflight accepts `exec`, `wait` and the two non-blocking notes to the user, which reach nobody in a noninteractive call. Inside code mode it accepts the shell, `apply_patch`, the clock and the MCP resource readers, which list nothing because no server is configured. Anything else stops preflight. |
| Claude Code tools | The shell and the file tools: `Bash`, `Edit`, `Glob`, `Grep`, `Read` and `Write`. Web search, subagents, skills, memory files and background tasks are off. |
| Cursor tools | Cursor's servers choose the tools and the CLI cannot limit the list. The CLI's permission rules, hooks and sandbox refuse web tools, MCP, image generation and subagents, and every command and file tool of a direction call. The required answer form is part of the prompt, because the CLI has no schema option. |
| Small files in the prompt | Small workspace files, up to 8,000 characters in all, are also shown in an agent's prompt. This saves model calls and adds no information: every file stays in the workspace. For Codex and Claude Code the prompt also names common programs that cannot run in the sandbox. Cursor's own skills are kept out, as the bundled skills of the others are. |
| Shared temp directory | The Codex permission profile also denies `/tmp`, which Codex otherwise leaves writable. An agent's `HOME` and `TMPDIR` point into its workspace. |
| Stand-in endpoint | A Codex provider pointed at a loopback Responses server uses no login and counts its usage as simulated. Only `http://127.0.0.1:PORT/v1` is accepted. |
| Access audit scope | A command is reported when it names a path or URL outside its workspace and the task's toolchain, or when its output shows a sandbox denial. A file tool is reported when its path is outside. System binaries in command position are not reported. The audit reads command text, so it can report a path that was only mentioned and miss one that was computed. |
