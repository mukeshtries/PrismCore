# PrismCore

PrismCore is a research framework for evaluator-driven search over candidate artifacts. Several tracks of coding agents improve one candidate, each along its own direction. Every agent works in a private workspace, and a trusted evaluator scores every round.

It runs locally, has no runtime dependencies and defaults to a deterministic offline provider that makes no model calls.

## Features

- **Two kinds of round.** The harness runs each round step by step, scoring every step with the real evaluator and reporting the result at the start of the next message. In an explore round a fresh agent builds one new idea and gets up to 3 fix steps if it does not beat the target. In an optimize round the agent that made a track's best version goes on in a copy of its session for 5 single-change steps, and the harness keeps better versions and restores the last kept file otherwise.
- **Progress decides.** A track explores until that stops paying. Then the best tracks optimize and the others get a new direction. A track that gains too little is offered the ideas of others, and a breakthrough is offered to all.
- **Private workspaces.** Workers and receivers are agents with tools. Each call gets a fresh directory holding exactly the files it may see. Only direction generation is a tool-free call.
- **Trusted evaluation.** The task defines its evaluator and its limits. A trusted driver computes every score and runs untrusted candidates in a sandboxed child process. Held-out data stays outside every workspace.
- **One budget.** Every call draws on one token budget, and a run ends when it is spent. There is no other limit. Reported, estimated and simulated usage are kept separate.
- **Reproducible runs.** Each run is an append-only, hash-linked log that can be audited, paused, resumed and forked.
- **Replaceable parts.** The provider, evaluator, worker and clock are injected.

## Requirements

- Python 3.11 or later on a POSIX system
- macOS for tasks with their own evaluator and for live execution, which rely on `sandbox-exec`
- Codex CLI with a saved ChatGPT login, Claude Code with a saved Claude subscription login or a subscription token, or the Cursor CLI with a saved subscription login, for live execution only

## Installation

```sh
git clone https://github.com/mukeshtries/PrismCore.git
cd PrismCore
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
pip install -e ./prismtrace
```

The repository holds two packages. PrismCore needs PrismTrace, so the first command installs both. The second makes PrismTrace editable too, so that a change to it takes effect without installing again.

## Quick start

Run the built-in demo, then verify and inspect it:

```sh
prismcore run runs/demo --seed 17
prismcore audit runs/demo
prismcore report runs/demo
```

The demo runs nine tracks with the fake model. Give it another budget, or run one track on a task with its own evaluator (macOS):

```sh
prismcore run runs/longer --tokens 20000
prismcore run runs/squared --task examples/task.json --profile solo --tokens 500
```

Three benchmarks run against local copies of their public data. Each has a README with the setup:

| Example | Tasks |
|---|---|
| [`examples/kernel`](examples/kernel/README.md) | The performance take-home: a Python program that builds a kernel |
| [`examples/frontiercs`](examples/frontiercs/README.md) | FrontierCS 0, 45, 46 and 167: C++ programs |
| [`examples/frontieror`](examples/frontieror/README.md) | FrontierOR martin, wang, wu and roberti: Python programs with NumPy |

Each run needs a new output directory. Runs contain task and evaluator records, so keep them private. `runs/` is ignored by Git.

## Commands

| Command | Purpose |
|---|---|
| `preview` | Show the tracks, the calls before the first round and the budget without running |
| `run` | Start a new run |
| `pause` / `resume` | Stop at a clean boundary and continue later |
| `fork` | Branch a clean prefix into an independent budget |
| `audit` | Verify a run without calling a provider or evaluator |
| `report` | Print the saved report |
| `prismtrace report` | Rebuild the stage files of a run that is not active |

A run also records what its workers did and writes one JSON file per search stage to `<run>/prismtrace/`. See [stage files](docs/usage.md#trace-and-stage-files).

Use `prismcore <command> --help` for all options.

## Settings

A run needs no profile. It has nine tracks, or another number with `--k` and `--depth`. `--profile solo` runs one track. Without `--live`, a run uses the fake model.

Live model calls happen only with `--live`, an explicit task and model, a token budget, a reservation, a maximum response and the retry limits. See [live execution](docs/usage.md#explicit-live-execution) before enabling them.

## Documentation

- [Usage guide](docs/usage.md): settings, budgets, recovery, custom tasks and live execution
- [Architecture](docs/architecture.md): package layout and run lifecycle
- Specifications: [search](docs/spec/search.md), [runtime](docs/spec/runtime.md), [model calls](docs/spec/model-calls.md), [acceptance](docs/spec/acceptance.md) and [experiments](docs/spec/experiments.md)

## Development

```sh
pip install -e ".[dev]"
pip install -e ./prismtrace
python -m unittest discover
python -m unittest discover -s prismtrace/tests
ruff check .
ruff format --check .
```

The test suite is offline and makes no model calls. Some tests are skipped unless their requirement is met:

| Tests | Requirement |
|---|---|
| Sandboxed candidate processes | macOS, and a shell that is not itself sandboxed |
| Real Codex CLI against a local stand-in server | Codex CLI installed with its saved model catalog. No login is used |
| Real Claude Code against a local stand-in server | Claude Code installed. No login is used |
| Real Cursor CLI against a local stand-in server | A current Cursor CLI, or its path in `PRISMCORE_TEST_CURSOR`. No login is used. Workspaces appear briefly in `~/.prismcore/calls` |
| Kernel example | `KERNEL_TAKEHOME` set to a local checkout |
| FrontierCS and FrontierOR on the real data | `FRONTIERCS`, or `FRONTIEROR_DATA` and `FRONTIEROR_PYTHON`, set as in their READMEs |
