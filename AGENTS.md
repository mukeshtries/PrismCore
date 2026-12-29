# Contributor instructions

For a change, open only the relevant specification and nearby code or tests.

| Change | Read |
|---|---|
| Package layout, run lifecycle | docs/architecture.md |
| Directions, parent selection, exchanges | docs/spec/search.md |
| Evaluator, isolation, replay, accounting | docs/spec/runtime.md |
| Model calls, context size, profiles | docs/spec/model-calls.md and the affected prompt in src/prismcore/prompts |
| Verification | docs/spec/acceptance.md and the relevant file in tests/fixtures |

- Keep changes focused. Avoid unrelated refactors.
- Run targeted tests while editing, then `python -m unittest discover` for a cross-cutting change. Run `ruff check .` and `ruff format .` before finishing.
- Use scripted providers during development. Never spend a live model budget implicitly.
- Keep these instructions out of runtime agent prompts.
- Preserve the acceptance fixtures.
- List any new module that affects search behavior in `METHODS` in src/prismcore/runtime/engine.py.
