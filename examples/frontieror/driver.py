"""Trusted driver for the FrontierOR tasks of the paper (github.com/Minw913/FrontierOR).

The candidate is a Python program with NumPy. It runs in the sandbox, once per instance. The
benchmark's own checker decides whether the solution is feasible and its objective is true. The
score follows the benchmark's staged_qte scorer.
"""

import argparse
import ast
import csv
import gzip
import json
import math
import subprocess
import sys
from pathlib import Path

HOME = Path(__file__).resolve().parent
# The benchmark excludes LP and MIP solvers. SciPy and the modelling packages contain or call them.
SOLVERS = {
    *("gurobipy", "ortools", "cplex", "docplex", "highspy", "mosek", "xpress", "coptpy", "pyscipopt"),
    *("scipy", "cvxpy", "cvxopt", "pulp", "pyomo", "mip", "clarabel", "ecos", "osqp", "scs", "glpk"),
    *("swiglpk", "cylp", "gekko", "picos", "linopy", "amplpy", "hexaly", "localsolver", "casadi"),
}
BOUNDARY = 0.01  # Within this gap a solution also earns the speed term.


def solver(source):
    """The first solver package a program imports, or None. A program that does not parse has none."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            called = getattr(node.func, "attr", getattr(node.func, "id", ""))
            names = [str(node.args[0].value)] if called in ("__import__", "import_module") else []
        for name in names:
            if name.partition(".")[0].lower() in SOLVERS:
                return name
    return None


def references(task):
    """The Gurobi run of each instance: its objective and its time."""
    with gzip.open(HOME / "references.csv.gz", "rt", newline="") as rows:
        found = {row["instance"]: row for row in csv.DictReader(rows) if row["task_id"] == task}
    return {
        name: (float(row["objective_value"]), min(float(row["runtime"]), float(row["time_limit"])))
        for name, row in found.items()
    }


def points(objective, seconds, reference):
    """1 minus the relative gap, and within 1% also how much faster than the reference it was."""
    best, limit = reference
    scale = abs(best) if abs(best) >= 1e-3 else max(abs(objective), 1e-3)
    gap = (objective - best) / scale
    if gap > BOUNDARY:
        return max(0.0, 1 - gap), gap
    return 1 - gap + max(0.0, 1 - seconds / limit), gap


def check(instance, solution, result):
    """Run the benchmark's checker. Returns its verdict."""
    command = [sys.executable, "-I", str(HOME / "feasibility_check.py")]
    command += ["--instance_path", str(instance), "--solution_path", str(solution)]
    done = subprocess.run([*command, "--result_path", str(result)], capture_output=True, text=True)
    if not result.is_file():
        raise SystemExit(f"the checker failed on {instance.name}: {done.stderr[-2000:]}")
    return json.loads(result.read_text())


def run(request, python, name, reference):
    work = Path(request["work"])
    root, instance = work / name, HOME / f"instances/{name}.json"
    root.mkdir()
    (root / request["name"]).write_text(request["artifact"])
    (root / "instance.json").write_bytes(instance.read_bytes())
    seconds = request["limits"]["time"]
    command = [python, "-B", request["name"], "--instance_path", "instance.json"]
    command += ["--solution_path", "solution.json", "--time_limit", f"{seconds:g}"]
    report = work / f"{name}-report.json"
    launcher = [*request["sandbox"], "--root", str(root), "--report", str(report), "--", *command]
    with open(work / f"{name}-errors.txt", "w+", errors="replace") as errors:
        subprocess.run(launcher, check=True, stdout=subprocess.DEVNULL, stderr=errors)
        errors.seek(0)
        said = errors.read()[-600:]
    outcome = json.loads(report.read_text())
    used = min(outcome["wall"], seconds)
    feedback = dict(instance=name, seconds=round(used, 2))
    row = dict(status=outcome["status"], score=0.0, feedback=feedback)
    # A solution written before the time ran out still counts, at the full time.
    if outcome["status"] not in ("ok", "timeout"):
        feedback["errors"] = said
        return row
    file = root / "solution.json"
    if file.is_symlink() or not file.is_file():
        feedback["detail"] = "no solution was written"
        return row if outcome["status"] == "timeout" else row | dict(status="invalid_output")
    try:
        solution = json.loads(file.read_text())
        objective = float(solution["objective_value"])
        if not math.isfinite(objective):
            raise ValueError("the objective is not finite")
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError) as problem:
        feedback["detail"] = f"the solution file is not valid: {problem}"[:300]
        return row | dict(status="invalid_output")
    verdict = check(instance, file, work / f"{name}-verdict.json")
    if verdict.get("feasible") is not True:
        feedback["violations"] = [str(text)[:200] for text in verdict.get("violations", [])[:5]]
        return row | dict(status="wrong_answer")
    score, gap = points(objective, used, reference)
    feedback |= dict(objective=objective, gap=round(gap, 6))
    return row | dict(status="ok", score=score)


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--task", required=True, help="the task's name in the reference table")
    cli.add_argument("--python", required=True, help="an interpreter with NumPy and nothing else")
    args = cli.parse_args()
    request = json.load(sys.stdin)
    package, known = solver(request["artifact"]), references(args.task)
    if package:
        note = f"the program imports the solver package {package}, so it was not run"
        rows = [dict(status="invalid_output", score=0.0, feedback=note) for _ in request["instances"]]
    else:
        # One instance at a time, so that no run shares its core with another.
        rows = [run(request, args.python, name, known[name]) for name in request["instances"]]
    status = "ok" if any(row["status"] == "ok" for row in rows) else rows[0]["status"]
    print(json.dumps(dict(status=status, score=sum(r["score"] for r in rows) / len(rows), feedback=rows)))


if __name__ == "__main__":
    main()
