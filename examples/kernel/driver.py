"""Trusted driver for the kernel take-home (github.com/anthropics/original_performance_takehome).

The candidate is perf_takehome.py, the Python file that builds the kernel. It is never imported
here. A sandboxed child imports it, builds the kernel once and returns the instruction program
as data. This driver validates that data and runs it on the pristine simulator, following
tests/submission_tests.py: eight correctness checks on fresh random inputs, then one cycle
count, on a single core. Any failure scores twice the baseline, as the take-home does.
"""

import json
import signal
import subprocess
import sys
from pathlib import Path

from frozen_problem import (
    N_CORES,
    SLOT_LIMITS,
    DebugInfo,
    Input,
    Machine,
    Tree,
    build_mem_image,
    reference_kernel2,
)

BASELINE = 147734
PENALTY = BASELINE * 2
ENGINES = set(SLOT_LIMITS) - {"debug"}
HOME = Path(__file__).resolve().parent


class Failure(Exception):
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status, self.detail = status, detail


def build(request, instance, forest):
    """Run the candidate in the sandboxed child and return its program as plain data."""
    child = Path(request["work"]) / "child"
    child.mkdir()
    (child / request["name"]).write_text(request["artifact"])
    # The candidate imports the simulator module. It gets a pristine copy, whatever the worker edited.
    for name in ("problem.py", "build.py"):
        (child / name).write_bytes((HOME / name).read_bytes())
    report = Path(request["work"]) / "report.json"
    sizes = [instance["forest_height"], len(forest.values), instance["batch_size"], instance["rounds"]]
    command = [sys.executable, "build.py", *map(str, sizes)]
    launcher = [*request["sandbox"], "--root", str(child), "--report", str(report), "--", *command]
    subprocess.run(launcher, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    outcome = json.loads(report.read_text())
    if outcome["status"] != "ok":
        raise Failure(outcome["status"], f"building the kernel ended with {outcome['status']}")
    try:
        return program((child / "program.json").read_text())
    except (OSError, ValueError, RecursionError) as problem:
        raise Failure("invalid_output", f"the kernel is not a valid instruction program: {problem}") from None


def program(text):
    """Accept only instruction bundles made of engine names, operation names and integers."""
    bundles = json.loads(text)
    if not isinstance(bundles, list):
        raise ValueError("expected a list of instruction bundles")
    result = []
    for bundle in bundles:
        if not isinstance(bundle, dict) or not set(bundle) <= ENGINES:
            raise ValueError("unknown engine")
        slots = {}
        for engine, rows in bundle.items():
            if not isinstance(rows, list) or not all(
                isinstance(row, list) and row and all(type(x) in (int, str) for x in row) for row in rows
            ):
                raise ValueError("a slot is a list of names and integers")
            slots[engine] = [tuple(row) for row in rows]
        result.append(slots)
    return result


def run(instrs, instance, forest):
    """One run of the take-home's kernel test on the pristine simulator. Returns the cycle count."""
    inp = Input.generate(forest, instance["batch_size"], instance["rounds"])
    mem = build_mem_image(forest, inp)
    machine = Machine(mem, instrs, DebugInfo(scratch_map={}), n_cores=N_CORES)
    machine.enable_pause = False
    machine.enable_debug = False
    machine.run()
    for reference in reference_kernel2(mem):
        pass
    start = reference[6]
    if machine.mem[start : start + len(inp.values)] != reference[start : start + len(inp.values)]:
        raise Failure("wrong_answer", "Incorrect output values")
    return machine.cycle


def expired(*_):
    raise Failure("timeout", "the kernel did not finish within the task's time limit")


def score(request, instance):
    checks = 0
    try:
        # A launcher that cannot start is not the candidate's failure. It ends the driver instead.
        instrs = build(request, instance, Tree.generate(instance["forest_height"]))
    except Failure as failure:
        return dict(
            status=failure.status, score=PENALTY, feedback=dict(checks_passed=0, detail=failure.detail)
        )
    try:
        signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL, request["limits"]["time"])
        try:
            for _ in range(instance["checks"]):
                run(instrs, instance, Tree.generate(instance["forest_height"]))
                checks += 1
            cycles = run(instrs, instance, Tree.generate(instance["forest_height"]))
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    except Failure as failure:
        feedback = dict(checks_passed=checks, detail=failure.detail)
        return dict(status=failure.status, score=PENALTY, feedback=feedback)
    except Exception as problem:
        # The simulator rejected the program: a bad address, an unknown operation, a full engine.
        detail = f"the simulator stopped: {type(problem).__name__}: {problem}"
        return dict(status="crash", score=PENALTY, feedback=dict(checks_passed=checks, detail=detail))
    feedback = dict(checks_passed=checks, cycles=cycles, speedup_over_baseline=round(BASELINE / cycles, 3))
    return dict(status="ok", score=cycles, feedback=feedback)


def main():
    request = json.load(sys.stdin)
    rows = [score(request, instance) for instance in request["instances"]]
    failed = [row["status"] for row in rows if row["status"] != "ok"]
    mean = sum(row["score"] for row in rows) / len(rows)
    print(json.dumps(dict(status=failed[0] if failed else "ok", score=mean, feedback=rows)))


if __name__ == "__main__":
    main()
