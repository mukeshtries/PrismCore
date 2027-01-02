# Runtime and task contract

Follows Polyphonic Agents (arXiv 2612.30761), Appendix A.2, A.4, A.6 and A.7. Where this file and the paper disagree, the paper wins. Composition (A.6) means the orchestration method relies only on the A.2 protocol: it reads the log and acts through operations, and a search method is restarted from that log.

## Task

A task supplies a public statement, the initial candidate, the candidate's artifact filename, an optional artifact size limit, public support files and which of them belong to the statement, an optional command that scores a candidate inside a workspace, a metric with min or max, training instances, optional held-out instances, a final scoring rule and its evaluator. Every limit that applies to a candidate comes from the task. The framework holds none.

A task file may reference other files and use `${NAME}` variables, so it can point at a local checkout without copying it. `PYTHON` and `PYTHON_PREFIX` default to the running interpreter.

## Trusted evaluation

The task defines its evaluator: the entry command of a trusted driver, the evaluator's files, read-only toolchain paths, and time, CPU and memory limits per instance.

- Candidates are untrusted. The driver runs each candidate in a separate sandboxed child process through the launcher the framework hands it, and computes the score itself from the data the child returns. The child sees only its own fresh directory and the toolchain. It cannot reach the driver, the evaluator's files, held-out data or the network.
- The launcher enforces the task's limits. Wall time and CPU time are always enforced. Memory is enforced by the kernel where it accepts the limit and otherwise checked from peak usage after exit. The launcher's report says which. A driver can hand the child one file on its standard input. The launcher opens it, so the child gets no path to it.
- A driver for inert data may declare no limits. It then gets no launcher and must not execute the candidate.
- The driver itself is trusted. It runs outside the sandbox in a fresh directory holding only the evaluator's files, with no time limit of its own.
- Keep the evaluator and held-out data outside every agent workspace. Expose only training results during search.
- Follow the task's own scoring rule. The driver returns a status, a score and feedback for every instance, plus the aggregate. One failed instance does not void the aggregate: a task may score it 0 and still take the mean, or assign a penalty. Accept any result whose structure is valid. Reject only nonfinite numbers, unknown statuses and a wrong instance count.
- Statuses come from a shared vocabulary: ok, wrong_answer, timeout, memory, crash, invalid_output and infrastructure.
- Cache results by run, evaluator identity, split, instance configuration and exact candidate contents. Coalesce concurrent duplicates. A cached evaluation costs zero new evaluations. Proposal tokens still count. Preserve the final scorer's independent repeats for stochastic tasks.
- Evaluations have their own concurrency limit, separate from agent calls. Pin them to dedicated cores where the operating system supports it and keep agent processes off those cores. Record in the manifest and the report when it does not.

## Assignment and event protocol

An assignment names an idle owned track, initial or evaluated parent, optional references and instruction. Its settings come from recorded configuration. Deliver changes at assignment boundaries. Record evaluation events and an assignment stop with reason and best export.

Every model call is a request with a role, actor, round, prompt, files keyed by relative path, the artifact path to collect and whether it is an agent call. The state machine builds requests deterministically from the log. A provider writes the files into the call's directory in the run, runs the call and collects the artifact. It never holds a run or evaluator handle.

An assignment may take several tries. The workspace belongs to the assignment: it stays, with its edits, until the call settles. Everything else belongs to one try and is new each time: the CLI home, the login link, the output schema and the model catalog. Log every try after the first as a retry event, so a crash during a retry is charged like any other interrupted call.

### Failure classes

| Class | Meaning | Effect |
|---|---|---|
| transient | A dropped connection, a server error, or anything not recognized below | Held and retried with backoff |
| limit | A usage limit, rate limit or quota | Held. The run pauses at once |
| auth | The login was refused or is unavailable | Held. The run pauses at once |
| interrupted | The run stopped the call because it paused, or the run crashed | Held until resume |
| request | Specific to this request: context length, an invalid request, a refusal or an incomplete response | Ends the assignment |
| timeout | The call reached `call_timeout`, or a worker went on for `patience` seconds without a better draft | Ends the assignment |
| steps | A worker began a step past `round_steps` | Ends the assignment |
| output | The turn finished, but its final message is missing or unusable | Ends the assignment |

A held assignment does not advance the round, enter the track's history, or consume a pending combination or migration batch.

Ending an assignment depends on its role. A worker's edited artifact is scored, and the best draft of the round replaces it when that scored better. Without an edit or a draft, record a failed attempt with the real reason. A receiver batch changes nothing and is logged with the reason. A direction call never ends this way, because no track can run without it: it stays held and the run pauses with the reason. Only unusable output from a direction call stops the run, with `invalid_direction`.

### One failing call and a provider outage

- Count consecutive transient failures per call. The count comes from the log, so it survives a resume. An interruption neither adds to it nor clears it.
- `call_failures` limits it. A call that reaches the limit ends its assignment if the provider works for others: another call has succeeded since this call began to fail, and no other call has begun to fail since the last success.
- Otherwise nothing distinguishes the failure from an outage. Keep the assignment and keep retrying. When no call has succeeded for `outage` seconds, pause the run. Only a reply from the model counts as a success, also one that was cut off at its step limit.
- After an assignment ends on a rejected request or on the limit, its track waits before its next call, with the same backoff. Such calls cost nothing, so without the wait a track could fail rounds without end. A timeout is charged and does not count toward an outage.

Use one append-only ordered log per run. Store artifacts, prompts, workspace files, replies and feedback by content digest. Each call's start event records its prompt digest and its file manifest as a map from path to blob digest. Each reply records its tool events. Derive state from the log. Projection tables and checkpoints are disposable. Preserve random seeds and decision order.

## Drafts

With `drafts` on, the run reads the artifact file of each working worker about once a second. A text that two looks agree on, that differs from the last one scored and that fits the task's size limit is submitted to the evaluator as `draft-CALL-N`, one at a time per call. Its result is logged as a draft event, and the state remembers the best one of each unfinished round.

- A reply that arrives while a draft of its call is being scored waits for that score, so the log fixes which version was the best.
- Drafts survive a pause and a crash. Resume takes the scores of accepted drafts from the evaluator's journal.
- A draft counts as an evaluation. When the evaluation limit is finite, a draft is skipped unless enough is left for every round under way and for the final score.
- Drafts are committed as they appear, so they cannot be combined with dispatch-order commits. They are off in scripted runs unless requested.

## Shared accounting

- Track every role under the same budget. Support tokens, wall time, evaluations per instance and cost when a price table is supplied. Any of them may be unbounded, but tokens, wall time, cost and rounds may not all be. Record raw usage fields. Count input and output once, treating included cached input and reasoning as subsets. Keep reported, estimated and simulated usage distinct. Never hardcode price assumptions.
- Missing or inconsistent usage never rejects a reply. A turn that counts no input tokens reported nothing. Estimate partial reports by adding one maximum response, and absent reports by the largest completed call in that role. If no prior call exists use the configured reservation. With sufficient samples, cap estimates at twice the fastest completed role rate times call duration. Record the sample threshold used. A confirmed refusal before generation costs zero.
- The reservation and the maximum response are required settings. A live run states both. A scripted run takes the scripted provider's values.
- Serialize admission and accounting across concurrent calls. Track in-flight reservations separately and reconcile on completion. Move migration clocks by charged usage, including estimates, never reservations. A soft limit blocks new assignments and wakes, allowing in-flight work to finish. A hard limit interrupts active agents when reached. An interrupted worker's artifact file is still its export. Record any overrun due to usage reporting latency.
- An agent call is limited only by the remaining wall time unless `call_timeout` is set. That limit applies to each try and ends only that call. Other tracks continue.
- The evaluation limit is optional and off by default. When set, count evaluations per instance. The evaluation server atomically rejects new uncached work when its limit is spent. Let admitted evaluations settle.
- Record the real elapsed time of every call, including one that is interrupted, so an interrupted call is never charged zero tokens.

## Isolation

Isolation combines private directories, one standard instruction and an observational audit.

- Each agent call gets a fresh private directory. The same instruction is appended to every agent prompt: work only in this directory and read nothing from other runs or shared temporary directories.
- Tool use is normal. Tool calls, command executions and file changes are recorded with the reply and are never errors. Unknown event types are logged and the call continues.
- At the end of each segment an audit inspects the recorded commands and reports each one that tried to reach outside its workspace, with the command as evidence. The audit is observational. It never changes a score, stops a run or removes a winner.
- Only a changed evaluator invalidates results. Each segment ends by comparing the evaluator's files with the digest recorded at run creation. A mismatch stops the run with no winner.

## Lifecycle

The state decides how a segment ends, in one place and from the log alone. While any assignment is held the segment can only end as paused, whatever budget is spent or error is recorded, and the report lists each held assignment with its reason. Otherwise the reason is a recorded error, then a spent budget, then a requested pause, then completed rounds. Every reason produces a report.

Resume finishes the held assignments first, also when no new work may start, and then ends with the real reason. If no wall time is left, or a hard limit is reached, a held call is not started again. Its workspace is read as it is, and an edited file is its export.

Pause or stop interrupts active agents after the configured grace. The grace has no fixed value in the engine. Interrupting an agent also stops every command it started. Let outstanding evaluations settle. After a pause or a crash, resume restarts the same assignment: the same round, parent, combination or migration batch, and the partly edited workspace. A half-finished file is not scored as that round's attempt. Only when the run is ending for good, such as a hard limit, is the partial file scored as the export. Resume by validating identity and reconciling pending evaluation IDs with the evaluator journal before continuing. Avoid duplicate charges, lost decisions or repeated direction generation. Refuse environment or search-method changes, which include the orchestration method, the directions switch and the harness. Other identity differences need explicit recorded approval, including runtime, model, effort and coordination changes. A live run requires an explicit task and never falls back to the demo task.

Fork only at a clean boundary with no running assignment or incomplete wake. Retain the prefix and search methods, separately report inherited usage, and start a fresh budget. Allow alternate coordination settings, including who decides on an exchange. A Fork-and-Flush run places its own forks and cannot be forked. The parent stays unchanged.

A read-only audit must validate sequence and artifact integrity, rebuild every request and compare its prompt and file manifest with the stored blobs, rebuild state and winner, and reconcile evaluation IDs and charges against the evaluator journal. It repeats the access audit and reports the same findings. No model or evaluator calls during replay.
