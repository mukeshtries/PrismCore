# Kernel example

An adapter for the performance take-home at [github.com/anthropics/original_performance_takehome](https://github.com/anthropics/original_performance_takehome). None of its code is stored here. Point the task at a local checkout:

```sh
git clone https://github.com/anthropics/original_performance_takehome /path/to/checkout
export KERNEL_TAKEHOME=/path/to/checkout
prismcore run runs/kernel --task examples/kernel/task.json --profile solo --tokens 200
```

The adapter was checked against revision `5452f74bd977807ac2e74f3d29432b9df6f25197`. The task records the SHA-256 of the checkout's `problem.py` and `tests/frozen_problem.py`, so a run made with one checkout cannot be resumed or audited against another.

## What is scored

The candidate is `perf_takehome.py`, the Python file that builds the kernel. A worker gets it in its workspace with `problem.py` and `tests/`, as in the take-home, and with `score.py`, which checks one random input and prints the cycle count. PrismCore scores every step with the real evaluator below.

| Step | Where | What happens |
|---|---|---|
| Build | Sandboxed child, no network, no access outside its directory | `build.py` imports the candidate, calls `KernelBuilder().build_kernel(...)` once and writes the instruction program to `program.json` |
| Validate | Trusted driver | `driver.py` accepts only bundles of engine names, operation names and integers |
| Score | Trusted driver | The program runs on `tests/frozen_problem.py` with one core: 8 correctness checks on fresh random inputs, then one cycle count |

The score is the cycle count, and lower is better. A kernel that cannot be built, is not a valid program, exceeds a limit or fails a check scores 295,468, twice the 147,734 cycles of the starting code. This is the take-home's own rule.

The candidate never runs in the driver's process, so it cannot patch the simulator, raise the core count or read the driver. The child gets its own pristine `problem.py`; editing that file in a workspace changes nothing.

## Differences from `tests/submission_tests.py`

- Debug slots are dropped from the program. The driver runs with debugging off, where they do nothing. A bundle left empty keeps its place, so jump targets and the cycle count are unchanged.
- The task's time limit (120 seconds) covers the build in the child and, separately, the driver's nine simulator runs. A kernel that never halts scores 295,468 instead of hanging the evaluation.
- The take-home's speed thresholds are not used. The score is the cycle count itself.

## Limits

The time, CPU and memory limits are in `task.json` under `evaluator.limits`. The task sets no artifact size limit.
