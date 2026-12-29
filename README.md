# PrismCore

PrismCore runs a local search over candidate artifacts. Independent tracks propose changes, a trusted evaluator scores them, and scheduled exchanges let tracks share improvements. The default demo uses a deterministic offline provider.

## Quick start

Use Python 3.11 or later on POSIX. The external checker example and its isolation tests require macOS.

```sh
cd Codex-Setup
python3 -m searchkit preview
python3 -m searchkit run runs/demo --seed 17
python3 -m searchkit audit runs/demo
python3 -m unittest discover -v
```

Use a fresh output directory for each run. See the [run guide](Codex-Setup/RUN.md) for profiles, budgets, pause, resume, forks and the external checker. The [offline verification report](Codex-Setup/logs/verification.json) records the test results and demo winner.
