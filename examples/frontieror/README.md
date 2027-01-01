# FrontierOR

The four tasks of the paper from [github.com/Minw913/FrontierOR](https://github.com/Minw913/FrontierOR). None of the benchmark's files are stored here. Its data is on Hugging Face under CC BY 4.0, and the tasks point at a local copy:

```sh
pip install huggingface_hub
python - /path/to/data <<'EOF'
import sys
from huggingface_hub import snapshot_download

tasks = ("martin-iradi2024", "wang2019", "wu2018", "roberti2015")
names = ("feasibility_check.py", "problem_description.txt", "*_schema.json", "instance/*")
snapshot_download(
    "frontieror/FrontierOR",
    repo_type="dataset",
    revision="ef42a2eac13595453f986d9df0b62e86e75ab596",
    local_dir=sys.argv[1],
    allow_patterns=["metadata/gurobi_references.csv.gz", *(f"tasks/{t}/{n}" for t in tasks for n in names)],
)
EOF
export FRONTIEROR_DATA=/path/to/data
```

The candidates need a Python with NumPy and no solver. Make it with the Python that runs PrismCore, outside `/tmp`, which agents cannot read:

```sh
python -m venv /path/to/numpy-only
/path/to/numpy-only/bin/pip install numpy
ln -sf "$(/path/to/numpy-only/bin/python -c 'import os, sys; print(os.path.realpath(sys.executable))')" \
  /path/to/numpy-only/bin/python
export FRONTIEROR_PYTHON=/path/to/numpy-only
prismcore run runs/wang --task examples/frontieror/wang.json --profile solo --rounds 1
```

The `ln` line makes `python` a direct link to the interpreter. Homebrew's Python otherwise goes through a folder that the agent sandbox does not open.

## What is scored

The candidate is `solution.py`. It runs once on each of the five large instances, one after the other, in the sandbox.

| Task | Benchmark name | Problem |
|---|---|---|
| `martin.json` | `martin-iradi2024` | Ships, berths and sailing speeds in several ports |
| `wang.json` | `wang2019` | Freight routes and the vehicles that carry them |
| `wu.json` | `wu2018` | Production lots on machines with limited capacity |
| `roberti.json` | `roberti2015` | Transport with a fixed cost for each route |

1. A program that imports a solver package, or SciPy, is not run and scores 0.
2. Each run has 40 seconds, one core and 2 GiB. A program that is still running is stopped. A complete solution file that it has already written counts, at the full 40 seconds.
3. The benchmark's `feasibility_check.py` decides whether the solution is valid and its objective is true. If not, the instance scores 0.
4. A valid solution scores 1 minus its relative gap to the benchmark's Gurobi solution, and at least 0. Within a 1% gap it also earns 1 minus its time divided by Gurobi's time, and at least 0. This is the benchmark's own rule.

The task score is the mean of the five instances. Higher is better, and the most is about 2 unless a solution beats the reference. The winner is scored five more times at the end, as in the paper.

## Differences from the benchmark

- **Solver check.** The driver looks for imports in the program's text. A solver could not run in any case, because the environment holds only NumPy.
- **Memory.** macOS does not enforce the limit while a program runs, so it is checked after the program ends.
- **Cores.** The paper gives each evaluation its own core, and repeats one that had to share. macOS cannot reserve a core, so times vary more. Time only matters within a 1% gap.
- **Starting programs.** The paper does not publish its own. The ones in `initial/` are short greedy rules. They give valid solutions on all five instances. Those for `wang` and `roberti` score about 0.74 and 0.84. Those for `martin` and `wu` score about 0.06 and 0, because their costs are about twice the reference or more.
