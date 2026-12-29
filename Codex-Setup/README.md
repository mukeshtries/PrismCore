# Codex setup

Unzip into a fresh folder. Open the folder containing `AGENTS.md` as the Codex project root. Start a new chat there and send this once.

> Execute BUILD.md end to end. Follow AGENTS.md, implement the specified search system from scratch, and run the offline acceptance checks. Keep working through failures. Report the evidence and anything still unverified.

No PDF, previous repository, API key or paid run is needed for the build. The files here are instructions, prompt templates and expected outcomes. Codex writes the software and tests.

### How to use less context

For later changes, ask for the specific change directly. For example, “Fix duplicate evaluation charging. Run the cache and budget tests.” The standing instructions route Codex to just the relevant contract.

### What to check in the result

- An ordinary round uses one fresh worker invocation per active track. The evaluator supplies the score.
- A nine-track run assigns directions in four initial invocations. A combined exchange at 50% takes at most nine receiver invocations, each handling four offers.
- The offline report separates actual provider usage from simulated counts. Inspect the cost preview before starting a live run.

The complete search behavior is in the reference profile. Solo and lean are separate cost-saving options. A successful offline run demonstrates control flow and accounting. Benchmark performance requires actual runs.
