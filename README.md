# PrismCore

PrismCore is a research framework for evaluator-driven search over candidate artifacts .Independent tracks follow distinct strategies, each worker is an agent that edits a candidate in its own private workspace, a trusted evaluator scores every candidate, and scheduled exchanges let tracks ignore or combine each other's results.

It runs locally, has no runtime dependencies and defaults to a deterministic offline provider that makes no model calls.

## Features

- **Structured exploration.** A direction tree assigns each track a fixed strategy. Tracks run concurrently and share results only at exchanges: at fixed shares of the budget, or with the adaptive method when a track gains too little or one finds a breakthrough.
- **Private workspaces.** Workers and receiving orchestrators are agents with tools. Each call gets a fresh directory holding exactly the files it may see. Only direction generation is a tool-free call.
- **Trusted evaluation.** The task defines its evaluator and its limits. A trusted driver computes every score and runs untrusted candidates in a sandboxed child process. Held-out data stays outside every workspace.
- **Shared accounting.** Every role draws on one budget covering tokens, wall time, evaluations and optional cost. A run ends when its budget is spent. Reported, estimated and simulated usage are kept separate.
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

Run the reference topology on a token budget, and a custom task with its own evaluator (macOS):

```sh
prismcore run runs/reference --profile reference --tokens 20000
prismcore run runs/squared --task examples/task.json --profile solo --rounds 3
```

The benchmarks of the paper run against local copies of their public data. Each has a README with the setup:

| Example | Tasks |
|---|---|
| [`examples/kernel`](examples/kernel/README.md) | The performance take-home: a Python program that builds a kernel |
| [`examples/frontiercs`](examples/frontiercs/README.md) | FrontierCS 0, 45, 46 and 167: C++ programs |
| [`examples/frontieror`](examples/frontieror/README.md) | FrontierOR martin, wang, wu and roberti: Python programs with NumPy |

Each run needs a new output directory. Runs contain task and evaluator records, so keep them private. `runs/` is ignored by Git.

## Commands

| Command | Purpose |
|---|---|
| `preview` | Estimate calls and usage without running |
| `run` | Start a new run |
| `pause` / `resume` | Stop at a clean boundary and continue later |
| `fork` | Branch a clean prefix into an independent budget |
| `audit` | Verify a run without calling a provider or evaluator |
| `report` | Print the saved report |
| `prismtrace report` | Rebuild the stage files of a run that is not active |

A run also records what its workers did and writes one JSON file per search stage to `<run>/prismtrace/`. See [stage files](docs/usage.md#trace-and-stage-files).

Use `prismcore <command> --help` for all options.

## Profiles

| Profile | Topology | Use |
|---|---|---|
| `offline` | 9 tracks by default, configurable | The demo: three rounds and a small budget with the scripted provider |
| `reference` | 9 tracks, high effort, 24 hour ceiling | The complete search behavior. Needs a token budget |
| `custom` | Any topology, 24 hour ceiling | Other widths and the paper's ablations |
| `fork-flush` | 4 branches, then the best one alone, with forks at 33% and 66% | The paper's multi-agent control. Needs a token budget |
| `solo` | 1 track, no exchange | Small tasks. Needs a bound such as `--rounds` |

Three switches turn parts of the method off, for comparisons: `--no-directions`, `--exchange score|combine` and `--schedule off`. See [comparisons](docs/usage.md#comparisons).

Live model calls happen only with `--live`, a named profile, an explicit model, a token budget, a reservation, a maximum response and the retry limits. See [live execution](docs/usage.md#explicit-live-execution) before enabling them.

## Documentation

- [Usage guide](docs/usage.md): profiles, budgets, recovery, custom tasks and live execution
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
