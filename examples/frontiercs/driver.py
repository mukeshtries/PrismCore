"""Trusted driver for the FrontierCS problems of the paper (github.com/FrontierCS/Frontier-CS).

The candidate is a C++17 program that reads one test case and prints a solution. It is compiled and
run only in the sandbox. The benchmark's own checker reads its output. The score is the mean over all
test cases, and a case that fails scores 0.
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOME = Path(__file__).resolve().parent
RATIO = re.compile(r"\bRatio: ([\d.]+)")
CELLS = re.compile(r"\bcells=(\d+)\b.*\barea=(\d+)\b")
OK, PARTIAL, BROKEN = 0, 7, 3  # Exit codes of a testlib checker. The last means the test itself failed.
BUILD = ["--time", "60", "--cpu", "60", "--memory", str(2 << 30)]


def compiler(tools, *arguments):
    flags = ["-isysroot", f"{tools}/SDKs/MacOSX.sdk", "-O2", "-std=gnu++17"]
    return [f"{tools}/usr/bin/clang++", *flags, *arguments]


def data(problem):
    """Every test case in order, and one digest of all of them."""
    cases = sorted((problem / "testdata").glob("*.in"), key=lambda path: int(path.stem))
    seen = hashlib.sha256()
    for case in cases:
        for path in (case, case.with_suffix(".ans")):
            seen.update(f"{path.name}:{hashlib.sha256(path.read_bytes()).hexdigest()}\n".encode())
    return cases, seen.hexdigest()


def build_checker(tools, work):
    command = compiler(tools, "-I", str(HOME), str(HOME / "chk.cc"), "-o", str(work / "checker"))
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode:
        raise SystemExit(f"the checker does not compile: {done.stderr[:2000]}")


def sandboxed(request, root, report, command, *options, output=subprocess.DEVNULL, errors=subprocess.DEVNULL):
    """Run one command through the launcher. A launcher that cannot start ends the driver."""
    launcher = [*request["sandbox"], *options, "--root", str(root), "--report", str(report), "--", *command]
    subprocess.run(launcher, check=True, stdout=output, stderr=errors)
    return json.loads(report.read_text())


def build_candidate(request, tools, work):
    """Compile the candidate. Returns an error text, or None."""
    root = work / "build"
    (root / "bits").mkdir(parents=True)
    (root / "bits/stdc++.h").write_bytes((HOME / "bits/stdc++.h").read_bytes())
    (root / request["name"]).write_text(request["artifact"])
    command = compiler(tools, "-I", ".", request["name"], "-o", "program")
    with open(work / "errors.txt", "w+") as errors:
        outcome = sandboxed(request, root, work / "build.json", command, *BUILD, errors=errors)
        errors.seek(0)
        return None if outcome["status"] == "ok" else f"{outcome['status']}: {errors.read(2000)}"


def judge(request, work, case, measure):
    """Run one case and have the checker score it."""
    number = case.stem
    root, output = work / f"case-{number}", work / f"output-{number}.txt"
    root.mkdir()
    program = work / "build" / "program"
    options = ["--read", str(work / "build"), "--stdin", str(case)]
    with open(output, "wb") as out:
        outcome = sandboxed(request, root, work / f"run-{number}.json", [str(program)], *options, output=out)
    feedback = dict(case=int(number), seconds=round(outcome["cpu"], 3))
    row = dict(status=outcome["status"], score=0.0, feedback=feedback)
    if outcome["status"] != "ok":
        return row
    command = [str(work / "checker"), str(case), str(output), str(case.with_suffix(".ans"))]
    done = subprocess.run(command, capture_output=True)
    said = " ".join(done.stderr.decode(errors="replace").split())[:300]
    if done.returncode == BROKEN or done.returncode < 0:
        raise SystemExit(f"the checker failed on case {number}: {said}")
    feedback["checker"] = said
    ratio, cells = RATIO.search(said), CELLS.search(said)
    if done.returncode not in (OK, PARTIAL) or not ratio:
        return row | dict(status="wrong_answer")
    row["score"] = int(cells[1]) / int(cells[2]) if measure == "density" else float(ratio[1])
    return row


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--problem", type=Path, required=True, help="algorithmic/problems/N of a checkout")
    cli.add_argument("--data", required=True, help="the expected digest of its test cases")
    cli.add_argument("--tools", required=True, help="the Xcode command line tools")
    cli.add_argument("--measure", choices=["points", "density"], default="points")
    cli.add_argument("--jobs", type=int, default=1, help="test cases to run at once")
    args = cli.parse_args()
    request = json.load(sys.stdin)
    work = Path(request["work"])
    known, digest = data(args.problem)
    if digest != args.data:
        raise SystemExit(f"the test cases of {args.problem} are not the expected ones: {digest}")
    cases = [known[number - 1] for number in request["instances"]]
    with ThreadPoolExecutor(args.jobs) as pool:
        checker = pool.submit(build_checker, args.tools, work)
        problem = build_candidate(request, args.tools, work)
        checker.result()
        if problem:
            # The same text once is enough.
            rows = [dict(status="invalid_output", score=0.0, feedback="") for _ in cases]
            rows[0]["feedback"] = f"the program does not compile: {problem}"
        else:
            rows = list(pool.map(lambda case: judge(request, work, case, args.measure), cases))
    # A failed case scores 0. Only a program that fails every case is a failed candidate.
    status = "ok" if any(row["status"] == "ok" for row in rows) else rows[0]["status"]
    score = sum(row["score"] for row in rows) / len(rows)
    print(json.dumps(dict(status=status, score=score, feedback=rows)))


if __name__ == "__main__":
    main()
