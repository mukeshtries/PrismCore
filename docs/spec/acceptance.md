# Acceptance criteria

The offline test suite covers these requirements. Expected data lives in `tests/fixtures`. Use the actual scheduler, assignment path, ledger and scorer. Script model responses, time and external processes. Do not substitute a fake coordinator that already knows the result.

## Search

- Verify the direction tree, counts and fields, including K=2 and L=3. Inject distinctive sentinel strings into artifacts and score records. Prove neither enters any split request. Prove a worker cannot see another track's marker before exchange or after ignoring it.
- In a nine-track reference run, prove no worker workspace or prompt holds another track's code unless that track combined it.
- In `exchange.json`, track labels also identify distinct initial artifacts. Each crossing is independent with all earlier thresholds consumed. Compare slot sets within each ordered batch. All tracks are active. For each half-budget case, reset the snapshot, attach distinct code and origin metadata, then check selection before and after one proposal. Preserve the direction. No reference survives into an ordinary round.
- Simultaneous decisions must see the same frozen snapshot even if a different receiver decides first. Check equal scores, duplicate payloads across slots, a lower-scoring reference, a rejected double combination and missing slots. A failed decision cannot partially apply an adoption.
- At most half the tracks build on one family, under both metric directions, both commit orders and with the adaptive method, including while several receivers decide at once. A full family can still be read as the reference. The prompt names the starting candidate that the worker then gets.
- An offer the track has already seen makes no call, also in a waiting batch and for the initial artifact, and the report and PrismTrace count it. A receiver that answers adopt changes nothing. A receiver reads what its track's earlier combinations gained. A paused run reaches the same decisions.
- The measure gives the listed weak rounds and breakthroughs on two recorded runs, under both metric directions and on other scales. A round that is worse than its start is weak even if it beats its track's old best. A round the provider broke is not measured.
- With the adaptive method, no exchange happens while every round is ordinary. One weak round brings offers and two bring a redirect. A breakthrough reaches every other track before its next round, and a busy track finishes its round first. A clock is refused.
- An idea is offered from the candidate that introduced it, also when that is no longer its track's best, with the exact patch, and never twice to one track. A redirect sees every other direction and all ideas, is offered only stronger candidates, and waits for a pending combination.
- Pausing and resuming a progress run with one call at a time changes no decision. A fork keeps its prefix, and both pass the audit.
- Test a local gain that loses globally, an imported improvement with no new evaluation, a failed proposal and a valid winner under both metric directions. Verify stop on all rounds completed and stop on budget. Run the reference topology with only a token budget set: it ends on tokens and fires all eleven migrations.
- Check both exchange rules against hand-made offers under both metric directions, then in complete runs without a receiver call. Audit each run. A run without directions makes no direction call, and no prompt mentions one.
- Fork-and-Flush: every phase starts from one state, only the leader runs between phases, the forks land at 33% and 66%, and a paused run resumes to the same result.
- A slow track does not delay the others.

## Workspaces and formatting

- Candidates over 100 KB pass through a four-offer migration.
- A worker that uses tools, writes a 2,000-character change and reports no usage still has its candidate scored and its tokens estimated.
- A missing, unreadable or oversized artifact is a failed attempt whose recorded reason reaches the next round. A failed call that edited the artifact is still evaluated.
- Every attempt of a track appears in its next workspace.
- A round may use its last step and still answer. One that goes past the limit is cut off, its edited artifact is scored, and the next round reads why. Prove it with a stub and with each real CLI.
- The best version saved during a round is its result when the last file is worse, broken or missing, also after a time limit, a pause or a crash. An audit rebuilds the same result.
- The tuning script finds the best combination under both metric directions, changes nothing when none is better, stops on time, leaves no files behind and names each mistake.

## Cost and isolation

- Use `costs.json` to check exact invocations and usage. For all-exchange counts, allow every receiver to reach every event. The usage example is an accounting trace, independent of worker completion order. Check the receiver work triggered by the threshold, including orchestrator costs. Verify no extra worker invocation to combine.
- Duplicate submissions in the cache test include simultaneous requests. Repeat with changed evaluator and split. Verify cache separation, no repeated evaluation charge and no suppressed model charge. Test missing and partial usage, refusal, soft stop, hard interrupt and simultaneous budget admission.
- Assert a deliberately invalid score, hidden marker or modified evaluator cannot silently become an eligible winner. One failed instance out of five gives the task's mean. Verify the child sandbox: no network, no read or write outside its directory, and the task's time limit.
- The access audit reports a command that reached outside its workspace and changes nothing else.
- Prove the live adapter handles malformed process output, unknown events and tool events without a retry loop or an error, and that a cancelled call leaves no command running.
- Drive the real Codex CLI from a local stand-in Responses server through a worker round: it runs a command, edits the artifact, fails to read a file outside the workspace, and the edited artifact is scored. Skip when the CLI is not installed.
- With every harness, prove that an agent's prompt shows its small files as they are when the try starts, also after a retry, and never a file outside. With Codex and Claude Code, prove that it names a program that cannot run and not one that the toolchain brings.
- Drive the real Claude Code from a local stand-in Messages server through the same worker round. Prove that its preflight refuses a sandbox that is off, a readable file outside, an open network, a visible login and a wrong tool list, and that a command can neither read nor write the CLI's private folder. Prove that a live call accepts only a subscription login, never passes an API key on, and stops before the CLI starts when the login is lost. Skip when the CLI is not installed.
- Drive the real Cursor CLI from a local stand-in service through the same worker round, a refusal of each class and an interrupted call that resumes in its workspace. Prove that its preflight refuses a readable file outside, a writable shared temporary folder, an open network, a command in a direction call, an API key, and an account without the read limit. Prove that no skill of the CLI enters the prompt, that the user's own Cursor folder stays unchanged, and that listing each model call leaves the charge the same. Skip when no current CLI is installed.
- Run the FrontierCS and FrontierOR drivers on small stand-in problems. Cover each failure of one case, a program that does not compile, a solver import, a finished solution from a stopped program, changed test data and a broken checker. Score every starting program on the real data. Skip that part when no data is configured.
- Score the kernel example's starting code and a broken kernel against a local checkout. Skip when no checkout is configured.

## Recovery and evidence

- Pause after a decision and during an evaluation. Resume once, preserve the pairing and reconcile the evaluation exactly once. Compare with an uninterrupted scripted run. Reject incompatible identities and dirty forks. Fork a clean prefix with migration disabled, verify independent budgets and an unchanged parent.
- A long outage mid-run wastes no rounds, loses no combination or migration, and ends in a clean pause. Resume finishes the run. A failed first direction call does not end the run. Killing the process during a combine round and resuming completes that same combine from its partly edited file, with nonzero tokens charged for the interrupted call. A usage-limit error pauses after the first refusal. Drive these with the real Codex CLI and the local stand-in server. Use the real Claude Code for the outage, its resume, a dropped connection and the usage limit too. With both, each try that fails on an outage, a limit, the login or the connection is exactly one request. Use the kernel example for the combine kill.
- On the login path, with a stub binary and a fake login: a dropped connection is retried in the same edited workspace, and SIGKILL followed by resume succeeds, also when the kill lands during a retry. Each try finds a clean CLI home.
- With the token budget spent, a usage limit, an outage and a pause on the last call in flight each end as paused with a report. Resume ends the run as `tokens`. The same holds for a spent evaluation limit and spent wall time.
- A dropped connection whose transcript contains 1403, 1429, 4011, login and quota is transient. Real 401 and 429 errors keep their class. A finished turn without a message is unusable output and its edited artifact is scored.
- A call that always fails while eight tracks succeed stops at `call_failures`, and its track continues with the next round. A failing receiver batch changes nothing and is logged. A rejected direction call pauses with its reason. An outage past the limit still wastes no round, and a provider that rejects every request ends in a pause.
- A timed-out call does not stop the other tracks. Its artifact is scored if it was edited.
- A task with 70 instances per candidate runs until its token budget is spent. A live run without a task is refused before any call.
- Audit without new model calls or evaluations. Detect a damaged blob, an altered recorded workspace file and an inconsistent evaluation ledger. Use a deterministic completion order in replay tests and vary it separately for race tests. Compare two seeded offline runs by ordered decisions, score trace and winner, excluding incidental timestamps and paths.
- Retain a compact machine-readable report. Separate passed, failed, skipped and unavailable live checks. Show measured call counts, unique evaluated proposals, cache hits, per-role usage and final winner ancestry.
