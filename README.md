# PrismCore

PrismCore is a research framework for evaluator-driven search over candidate artifacts. Independent tracks follow distinct strategies and propose changes, a trusted evaluator scores every proposal, and scheduled exchanges let tracks ignore, adopt or combine each other's results.

It runs locally, has no runtime dependencies and defaults to a deterministic offline provider that makes no model calls.

## Features

- **Structured exploration.** A direction tree assigns each track a fixed strategy. Tracks run concurrently and share results only at exchange milestones.
- **Trusted evaluation.** Models never set their own scores. Held-out data stays outside model views, and external checkers run in a sandbox.
- **Shared accounting.** Every role draws on one budget covering tokens, wall time, evaluations and optional cost. Reported, estimated and simulated usage are kept separate.
- **Reproducible runs.** Each run is an append-only, hash-linked log that can be audited, paused, resumed and forked.
- **Replaceable parts.** The provider, evaluator, worker and clock are injected.

## Requirements

- Python 3.11 or later on a POSIX system
- macOS for external checkers and live execution, which rely on `sandbox-exec`
- Codex CLI with a saved ChatGPT login, for live execution only

## Installation

```sh
git clone https://github.com/mukeshtries/PrismCore.git
cd PrismCore
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

## Quick start

Run the built-in demo, then verify and inspect it:

```sh
prismcore run runs/demo --seed 17
prismcore audit runs/demo
prismcore report runs/demo
```

Run a custom task with its own checker (macOS):

```sh
prismcore run runs/squared --task examples/task.json --profile solo
```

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

Use `prismcore <command> --help` for all options.

## Profiles

| Profile | Topology | Use |
|---|---|---|
| `offline` | 9 tracks by default, configurable | Development and testing with the scripted provider |
| `reference` | 9 tracks, high effort | The complete search behavior |
| `lean` | 4 tracks, short history, compact edits | Smaller searches |
| `solo` | 1 track, no exchange | Small tasks |

Live model calls happen only with `--live`, a named profile, an explicit model and a token budget. See [live execution](docs/usage.md#explicit-live-execution) before enabling them.

## Documentation

- [Usage guide](docs/usage.md): profiles, budgets, recovery, custom tasks and live execution
- [Architecture](docs/architecture.md): package layout and run lifecycle
- Specifications: [search](docs/spec/search.md), [runtime](docs/spec/runtime.md), [model calls](docs/spec/model-calls.md), [acceptance](docs/spec/acceptance.md) and [experiments](docs/spec/experiments.md)

## Development

```sh
pip install -e ".[dev]"
python -m unittest discover
ruff check .
ruff format --check .
```

The test suite is offline and makes no model calls. Its process isolation tests require macOS.
