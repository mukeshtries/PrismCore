# Runtime and task contract

## Trusted evaluation

A task supplies a public statement, initial artifact, metric with min or max, training instances, optional held-out instances, evaluator and final scoring rule. Preserve its official checker, aggregation and penalties. A worker cannot set the accepted score.

Keep the evaluator and held-out data outside every model workspace. Expose only training results during search. Run candidates with time, resource, path and network restrictions. Use a genuinely isolated executor for untrusted executable artifacts. A temporary directory alone provides no security boundary. The offline example may use a data-only candidate and trusted scorer. Check evaluator digests and flag unexpected processes and out-of-scope commands at segment end. Isolate timing-sensitive evaluations on dedicated cores.

Return per-instance status, score and feedback, including wrong answer, timeout or crash. Distinguish invalid output, infrastructure failure and valid low scores. Cache results by run, evaluator identity, split, instance configuration and exact candidate contents. Coalesce concurrent duplicates. A cached evaluation costs zero new evaluations. Proposal tokens still count. Preserve the final scorer's independent repeats for stochastic tasks.

## Assignment and event protocol

An assignment names an idle owned track, initial or evaluated parent, optional references, instruction and token or evaluation allowance. Its settings come from recorded configuration. Runtime operations include start, stop, wait and record message. Enforce ownership. Log allowed and refused operations with the triggering wake. Each wake reads only its recorded view. Deliver changes at assignment boundaries. Record evaluation events and an assignment stop with reason and best export.

Use one append-only ordered log per run. Store large artifacts, prompts, views and feedback by content digest. Log identity, sequence, actor, role, track, round, parentage, operation, outcome, usage and references where applicable. Derive state from the log. Keep agent directories private, pass only authorized files, and rebuild views without exposing the log. Projection tables and checkpoints are disposable. Preserve random seeds and decision order.

## Shared accounting

- Track every role under the same budget. Support tokens, wall time, evaluations per instance and cost when a price table is supplied. Record raw usage fields. Count input and output once, treating included cached input and reasoning as subsets. Keep reported, estimated and simulated usage distinct. Never hardcode price assumptions.
- For missing usage after generation, estimate partial reports by adding one maximum response, and absent reports by the largest completed call in that role. If no prior call exists use an explicit conservative configured reservation. With sufficient samples, cap estimates at twice the fastest completed role rate times call duration. Record the sample threshold used. A confirmed refusal before generation costs zero.
- Serialize admission and accounting across concurrent calls. Track in-flight reservations separately and reconcile on completion. Move migration clocks by charged usage, including estimates, never reservations. A soft limit blocks new assignments and wakes, allowing in-flight work to finish. A hard limit interrupts active agents when reached, with bounded export time. Record any overrun due to usage reporting latency. Do not promise exact interruption inside an opaque provider call.
- The evaluation server atomically rejects new uncached work when its limit is spent. Let admitted evaluations settle. Check assignment token limits after each proposal's evaluation response. A single proposal can overshoot its assignment allowance. Report the best qualifying result and the stop boundary.

## Lifecycle

Pause or stop active workers with a short export window. Let outstanding evaluations settle and log assignment ends. Resume by validating identity and reconciling pending evaluation IDs with the evaluator journal before continuing. Avoid duplicate charges, lost decisions or repeated direction generation. Refuse environment or search-method changes. Other identity differences need explicit recorded approval, including runtime, model, effort and coordination changes.

Fork only at a clean boundary with no running assignment or incomplete wake. Retain the prefix and search methods, separately report inherited usage, and start a fresh budget. Allow alternate coordination settings. The parent stays unchanged.

A read-only audit must validate sequence and artifact integrity, rebuild views, state and winner, reconcile evaluation IDs and charges against the evaluator journal, and flag isolation violations. No model or evaluator calls during replay.
