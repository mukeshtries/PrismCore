# Optional replication notes

Use only when asked to run a comparison or add a benchmark. Keep experiment values out of the development defaults. Never allocate a live budget from this file.

## Comparable runs

Hold task, split, model, effort, evaluator, initial artifact and total spend constant across methods. Use high effort, a 24-hour cap and no agent internet access for the reference experiments. Keep raw usage and score curves. Report mean and standard deviation across at least two runs, with run seeds and versions. The reported configurations used gpt-6-luna with 200M tokens on each computer science and operations research task and 500M on the kernel, or gpt-6.1-sol with 1B on the kernel. Preserve model identifiers as metadata. Do not assume availability or silently substitute models.

- Compare fixed directions enabled and disabled (`--no-directions`). For the separate exchange ablation, admit every migrant by score (`--exchange score`). Keep selective decisions as the reference. Another control combines only the top improving migrant with a generic note (`--exchange combine`).
- Compare with Fork-and-Flush at the same total spend (`--profile fork-flush`). The other systems of the paper need their authors' code. See the last section.
- The paper repeats its FrontierCS 0 comparison with Claude Code (`--harness claude`).
- For a common-prefix study use two groups of two. Fork after 25 rounds with no exchange. Continue one branch without exchange and enable within-group every four rounds and cross-group every eight on the other. Record the starting offset explicitly.
- Compare widths 1, 4, 9 and 16 with round schedules from the start. For a smaller diagnostic, compare one track for 100 evaluations against four tracks for 25 each without exchange. Report the observed difference and actual tokens. Treat this as a diagnostic, never an automatic policy.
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
