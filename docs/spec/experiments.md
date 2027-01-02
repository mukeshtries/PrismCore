# Optional replication notes

Use only when asked to run a comparison or add a benchmark. Keep experiment values out of the development defaults. Never allocate a live budget from this file.

## Comparable runs

Hold task, split, model, effort, evaluator, initial artifact and token budget constant. Keep raw usage and score curves. Report mean and standard deviation across at least two runs, with run seeds and versions. Preserve model identifiers as metadata. Do not assume availability or silently substitute models.

- The search has one version, so a comparison is between topologies, models, agents or the numeric settings of the search, never between methods. Compare another version of the code only with runs made by that version.
- Widths of 1, 4, 9 and 16 tracks are `--profile solo`, `--k 2 --depth 2`, the default and `--k 4 --depth 2`.
- For each kind of round, report how many there were, how many improved the track's best and the run's best, and their tokens. `prismtrace report` prints these.
- Record first-time versus repeated offers, decision type, parent source, improvement over the previous global best and whether a combination retained material from its reference. For the line-overlap diagnostic count at least three reference-only lines in the child, excluding comments, imports and lines shorter than 16 characters. Do not turn observed action frequencies into quotas.

## Task bindings

The tasks are in `examples/frontiercs`, `examples/frontieror` and `examples/kernel`. Their READMEs list every difference from the benchmarks.

| Suite | Preserve |
|---|---|
| FrontierCS | C++17 programs, original per-case checkers, maximize mean. Task 0 uses density on 70 cases. Tasks 45, 46 and 167 use points divided by 100 over 15, 15 and 150 cases. |
| FrontierOR | martin, wang, wu, roberti. Python and NumPy, no solvers. Five cases each, 40 s per case, 2 GiB, one dedicated core. Preserve the official gap and speed score. Independently rescore the winner five times and report the mean. |
| Simulated kernel | Single core, tree height 10, batch 256, 16 passes. Verify eight fresh random trials, then measure cycles once. Minimize. Initial 147,734 cycles. Failed correctness receives the official 295,468 penalty. |

## Importing another system

Pin the authorized source and record its revision, original entry point, tests and deviations. Preserve the source scorer and task splits. For a search method map context, proposal and loop inputs, outputs, consumers, code and prompts. Compare source tests, agent inputs and scripted call traces before use. Check positive and negative controls, hidden split isolation and score parity against the source. Record live parity separately when authorized.
