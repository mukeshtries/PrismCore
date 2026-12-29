# Project instructions

For the initial build, follow `BUILD.md` to completion in one session. Keep this project independent. Use neutral names throughout.

For a change, open only the relevant contract and nearby code or tests.

| Change | Read |
|---|---|
| Directions, parent selection, exchanges | spec/search.md |
| Evaluator, isolation, replay, accounting | spec/runtime.md |
| Model calls, context size, profiles | spec/calls.md and the affected prompt |
| Verification | checks/acceptance.md and the relevant fixture |

Work directly. Skip separate planning or review agents, repeated summaries, repo-wide dumps and unrelated refactors. Search for symbols, read narrow ranges and inspect the first failing assertion. Keep full logs on disk. Run targeted tests while editing, then the offline suite for the initial build or a cross-cutting change.

Use scripted providers during development. Never spend a live model budget implicitly. Keep project instructions out of runtime agent prompts. Preserve the acceptance inputs. Finish with results, observed counts and genuine gaps.
