# Acceptance checks for Codex

Translate these requirements into executable offline tests. Read expected data from the JSON files. Use the actual scheduler, assignment path, ledger and scorer. Script model responses, time and external processes. Do not substitute a fake coordinator that already knows the result.

## Search

- Verify the direction tree, counts and fields, including K=2 and L=3. Inject distinctive sentinel strings into artifacts and score records. Prove neither enters any split request. Prove a worker cannot see another track's marker before exchange or after ignoring it.
- In `exchange.json`, track labels also identify distinct initial artifacts. Each crossing is independent with all earlier thresholds consumed. Compare slot sets within each ordered batch. All tracks are active. For each half-budget case, reset the snapshot, attach distinct code and origin metadata, then check selection before and after one proposal. Preserve the direction. No reference survives into an ordinary round.
- Simultaneous decisions must see the same frozen snapshot even if a different receiver adopts first. Check equal scores, duplicate payloads across slots, a lower-scoring reference, a rejected double combination, missing slots and mismatched edit bases. A failed decision cannot partially apply an adoption.
- Test a local gain that loses globally, an imported improvement with no new evaluation, a failed proposal and a valid winner under both metric directions. Verify stop on all rounds completed and stop on budget.

## Cost and isolation

- Use `costs.json` to check exact invocations and usage. For all-exchange counts, allow every receiver to reach every event. The usage example is an accounting trace, independent of worker completion order. Check the receiver work triggered by the threshold, including coordinator costs. Verify no extra worker invocation to combine.
- Duplicate submissions in the cache test include simultaneous requests. Repeat with changed evaluator and split. Verify cache separation, no repeated evaluation charge and no suppressed model charge. Test missing and partial usage, refusal, soft stop, hard interrupt and simultaneous budget admission.
- Assert a deliberately invalid score, hidden marker or modified evaluator cannot silently become an eligible winner. Verify temporary files, timeouts, untrusted candidate boundaries and private views. Prove the live adapter handles malformed process output without a retry loop.

## Recovery and evidence

- Pause after a decision and during an evaluation. Resume once, preserve the pairing and reconcile the evaluation exactly once. Compare with an uninterrupted scripted run. Reject incompatible identities and dirty forks. Fork a clean prefix with migration disabled, verify independent budgets and an unchanged parent.
- Audit without new model calls or evaluations. Detect a damaged blob, altered recorded view and inconsistent evaluation ledger. Use a deterministic completion order in replay tests and vary it separately for race tests. Compare two seeded offline runs by ordered decisions, score trace and winner, excluding incidental timestamps and paths.
- Retain a compact machine-readable report. Separate passed, failed, skipped and unavailable live checks. Show measured call counts, unique evaluated proposals, cache hits, per-role usage and final winner ancestry.
