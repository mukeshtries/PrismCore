# FrontierCS

The four problems of the paper from [github.com/FrontierCS/Frontier-CS](https://github.com/FrontierCS/Frontier-CS): 0, 45, 46 and 167. None of the benchmark's files are stored here. Point the tasks at a local checkout:

```sh
git clone --filter=blob:none --sparse https://github.com/FrontierCS/Frontier-CS.git /path/to/checkout
cd /path/to/checkout
git checkout 61bfa6dd95caeca4bbafbd1dd4afd0966245f390
git sparse-checkout set algorithmic/judge algorithmic/problems/0 algorithmic/problems/45 algorithmic/problems/46 algorithmic/problems/167
export FRONTIERCS=/path/to/checkout
prismcore run runs/cs0 --task examples/frontiercs/cs0.json --profile solo --rounds 1
```

The tasks need macOS and the Xcode command line tools in `/Library/Developer/CommandLineTools`. Each task holds a digest of its problem's test cases. Another version of the data stops the evaluation instead of giving a score that cannot be compared.

## What is scored

The candidate is `solution.cpp`, a C++17 program that reads one test case and prints a solution.

| Task | Problem | Test cases | Processor time and memory per case | Score of a case |
|---|---|---|---|---|
| `cs0.json` | Pack polyominoes into a small rectangle | 70 | 2 s, 256 MB | Occupied cells divided by the area of the rectangle |
| `cs45.json` | Balanced graph partition | 15 | 1 s, 512 MB | Points divided by 100 |
| `cs46.json` | Job shop scheduling | 15 | 1 s, 512 MB | Points divided by 100 |
| `cs167.json` | One polygon that holds many fish of one kind and few of the other | 150 | 10 s, 256 MB | Points divided by 100 |

1. The candidate is compiled once, in the sandbox.
2. It runs once per test case, in the sandbox, with the test case on its standard input. It cannot read the test files.
3. The benchmark's own checker, compiled from the checkout, reads the output. Its points or its cell counts give the score.

The task score is the mean over all cases, and higher is better. A case that crashes, runs too long or prints an invalid solution scores 0, and the other cases still count.

## Differences from the benchmark

- **Compiler.** Apple's clang, where the benchmark's judge uses g++. `bits/stdc++.h` is a small header here, because clang has none. A worker gets the same header.
- **Limits.** Processor time is limited to the problem's time limit and elapsed time to twice that, as in the judge. macOS does not enforce a memory limit while a program runs, so memory is checked after it ends.
- **Starting programs.** The paper does not publish its own. The ones in `initial/` are short, valid and weak.
- **Cores.** macOS cannot reserve a core for a program. `cs45` and `cs46` run one case at a time. `cs0` and `cs167` run four at once, because a candidate that uses all its time would otherwise take 2 and 25 minutes to score. A candidate that stops just before its limit can lose a case on a busy machine. Set `--jobs` to 1 in the task file to avoid this.
