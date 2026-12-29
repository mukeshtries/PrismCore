# Model calls and token control

## Profiles

| Profile | Scope |
|---|---|
| reference | K=3, L=2, fixed directions and both exchange schedules. Same configured model, high reasoning effort for every role, 24 h ceiling. Require an explicit live token budget. |
| solo | Optional low-cost path for small tasks. One worker with the task as its instruction, no direction generator or exchange. |
| lean | Optional smaller search. K=2, L=2, same decision rules, short local history and compact edits. Make effort configurable. |
| offline | Scripted provider and deterministic clock. Can exercise any topology. No network or billable model calls. |

Default CLI execution to offline. Keep live profile selection explicit. Do not shrink a reference run silently. Label implementation choices and profile differences in the manifest. Provide migration-off and round-based schedule switches for controlled comparisons.

## Call boundaries

- Instantiate only the matching template in `src/prismcore/prompts/`. Send the minimal typed view from the search contract. Keep task text stable. Include each distinct artifact once per view by local ID, with contents or a private local file. Never substitute only a score or summary when code is required.
- No per-round coordinator, critic, reflection, rewrite or summarization call. Derive context and bookkeeping in code. Have the worker return summary and change with its proposal. A worker invocation may contain multiple provider turns. Count every turn, tool context and billable retry in the usage ledger.
- For a small edit, accept a precise replacement against an identified parent, or extract the worker's changed artifact from its private workspace. Verify the parent and exact match before applying edits. Reject ambiguous edits. Allow a complete artifact for major changes. Avoid echoing full unchanged files in final messages.
- Bound history by a configurable window, default 6 recent local entries, 2 in lean. Preserve score, status and a one-line change for each. Keep the parent's actionable feedback. Save long diagnostics locally. Lean can trim repetitive feedback, retaining failures. Never silently truncate the task, required code or direction. If essential context cannot fit, stop with the measured size.
- No automatic paid retries by default. An invalid worker result counts as a failed attempt with brief feedback. An invalid receiver batch makes no changes and records a protocol error. Charge usage even on failure.

## Required response fields

Validate strict structured results locally. Supply the schema through the provider where supported. These field names are interface choices.

| Role | Output |
|---|---|
| Split | Ordered list of K directions with representation, construction and improvement |
| Worker | Exactly one artifact or parent-bound edit set, plus summary and last change |
| Receiver | Decisions with slot ID, action, short reason and a nonempty integration note for the single optional combination |

The runtime owns actor, parent, score and usage metadata. Do not accept model-written overrides. Keep raw provider diagnostics out of subsequent prompts.

## Provider contract

Build a deterministic scripted provider plus a noninteractive Codex CLI adapter. Validate supported flags and event fields against the installed CLI before live use. Use a fresh private working directory/session for each invocation, machine-readable results, strict role schemas and no inherited project history. Direction calls must be tool-free. Restrict workers to their assigned files. Disable web access, unrelated integrations and delegation. Refuse live mode when the requested isolation or usage reporting cannot be provided. Test the process boundary with a local stand-in. Never use a development session as a worker.

## Preview and report

Before live execution, show topology, direction calls, planned rounds, possible exchange batches, budget and expected usage from measured per-role averages when available. Otherwise show counts and mark cost unknown. For K=3 and L=2, four initial calls plus nine workers per full ordinary round. All eleven exchange times with nine active recipients add at most 99 receiver invocations total. A combination uses the next normal worker slot.

Expose totals by role and track, cache hits, unique evaluations, actual and estimated tokens, tokens per unique evaluated proposal, and score versus cumulative usage. Use the report to identify waste. Avoid any fixed savings claim.
