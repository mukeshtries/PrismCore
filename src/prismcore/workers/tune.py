"""Try many settings of the candidate in one step, and keep the best.

    python3 context/tune.py                                   list the settings in the candidate
    python3 context/tune.py width=4,8,16 bias=-2:2 fast=True,False
    python3 context/tune.py width@120=4,8                     the one on line 120

A setting is a name that the candidate gives a plain number, True, False, None or a quoted string.
`1:9` means every whole number from 1 to 9, and `1:9:2` every second one. Every combination is tried,
or a random choice of them when there are more than --trials. The best is written into the candidate
only if it beats the current one.

This file runs alone in an agent's workspace. It uses the standard library and no part of PrismCore.
"""

import argparse
import itertools
import json
import math
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

LITERAL = r"[-+]?(?:\d[\d_]*\.?[\d_]*|\.\d[\d_]*)(?:[eE][-+]?\d+)?|True|False|None|true|false|'[^'\n]*'|\"[^\"\n]*\""
SETTING = re.compile(
    r"(?<![\w.])([A-Za-z_]\w*)(?:\s*:\s*[\w.]+)?\s*=\s*(" + LITERAL + r")(?=\s*(?:[,;)\]}#\n]|//|$))"
)
RANGE = re.compile(r"(-?\d+):(-?\d+)(?::(\d+))?")
# What a copy of the workspace leaves out: the run's own files, other candidates and caches.
SKIPPED = ("context", "reference", "__pycache__")


def settings(text):
    """Every setting in the text: its name, line, and where its value starts and ends."""
    return [(m[1], text.count("\n", 0, m.start(1)) + 1, m.start(2), m.end(2)) for m in SETTING.finditer(text)]


def values(given):
    """The values that one argument asks for."""
    found = []
    for item in given.split(","):
        span = RANGE.fullmatch(item.strip())
        if span:
            found += map(str, range(int(span[1]), int(span[2]) + 1, int(span[3] or 1)))
        elif item.strip():
            found.append(item.strip())
    return list(dict.fromkeys(found))


def choose(text, arguments):
    """The place and the values of each setting that the arguments name."""
    known, chosen = settings(text), []
    for argument in arguments:
        target, equals, given = argument.partition("=")
        name, _, line = target.strip().partition("@")
        places = [row for row in known if row[0] == name and line in ("", str(row[1]))]
        if not equals or not values(given):
            sys.exit(f"{argument!r} is not of the form name=value,value")
        if not places:
            sys.exit(f"no setting {target!r} with a plain value. Run without arguments to list them")
        # A later place is usually the call, which overrides a default given earlier.
        place = places[-1]
        if len(places) > 1:
            others = ", ".join(f"{name}@{row[1]}" for row in places[:-1])
            print(f"{name}: using line {place[1]}. Also available: {others}")
        if any(place[2] == row[0][2] for row in chosen):
            sys.exit(f"{target} is given twice")
        chosen.append((place, values(given)))
    return chosen


def fill(text, places, combination):
    """The text with one value in each place."""
    for place, value in sorted(zip(places, combination), key=lambda row: -row[0][2]):
        text = text[: place[2]] + value + text[place[3] :]
    return text


def combinations(options, limit, seed):
    """All combinations in random order, or `limit` random ones when there are more."""
    total, rng = math.prod(map(len, options)), random.Random(seed)
    if total <= limit:
        rows = list(itertools.product(*options))
        rng.shuffle(rows)
        return rows, total
    rows = {}
    while len(rows) < limit:
        rows[tuple(rng.choice(option) for option in options)] = None
    return list(rows), total


class Scorer:
    """Scores one text at a time in each of several copies of the workspace."""

    def __init__(self, root, artifact, command, timeout, deadline):
        self.root, self.artifact, self.command = root, artifact, command
        self.timeout, self.deadline = timeout, deadline
        self.free = []

    def copy(self, folder):
        def skipped(path, names):
            top = Path(path) == self.root
            return [n for n in names if n.startswith(".") or n == "__pycache__" or (top and n in SKIPPED)]

        shutil.copytree(self.root, folder, ignore=skipped)
        self.free.append(folder)

    def score(self, text):
        """The score and the end of the output. The score is None when the candidate is not valid."""
        left = min(self.timeout, self.deadline - time.monotonic())
        if left <= 0:
            return None, "no time left"
        folder = self.free.pop()
        try:
            (folder / self.artifact).write_text(text)
            # Two settings of the same length within a second would otherwise share one cached module.
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
            process = subprocess.Popen(
                self.command,
                cwd=str(folder),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                output = process.communicate(timeout=left)[0].decode(errors="replace").strip()
            except subprocess.TimeoutExpired:
                return None, "no time left" if left < self.timeout else f"took over {self.timeout:g} seconds"
            finally:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                process.wait()
                process.stdout.close()
            last = output.splitlines()[-1] if output else ""
            try:
                value = float(last)
            except ValueError:
                value = math.nan
            if process.returncode or not math.isfinite(value):
                return None, output[-600:] or f"exit code {process.returncode}"
            return value, last
        finally:
            self.free.append(folder)


def main(argv=None):
    root = Path(__file__).resolve().parent.parent
    task = json.loads((root / "context" / "tune.json").read_text())
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("settings", nargs="*", help="name=value,value or name@line=value,value")
    parser.add_argument("--score", help="a command that prints the score as its last line")
    parser.add_argument("--trials", type=int, default=300, help="most combinations to try")
    parser.add_argument("--seconds", type=float, default=90, help="time for the whole search")
    parser.add_argument("--timeout", type=float, default=30, help="seconds for one combination")
    parser.add_argument("--jobs", type=int, default=max(1, min(4, (os.cpu_count() or 2) // 2)))
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args(argv)
    path = root / task["artifact"]
    text = path.read_text()
    if not args.settings:
        for name, line, start, end in settings(text):
            print(f"{name}@{line}={text[start:end]}")
        return
    command = shlex.split(args.score) if args.score else task["score"]
    if not command:
        sys.exit("this task has no scoring command. Give one that prints the score as its last line: --score")
    chosen = choose(text, args.settings)
    places = [place for place, _ in chosen]
    rows, total = combinations([options for _, options in chosen], max(1, args.trials), args.seed)
    better = (lambda a, b: a < b) if task["metric"] == "min" else (lambda a, b: a > b)

    (root / ".tmp").mkdir(exist_ok=True)
    work = root / ".tmp" / f"tune-{os.getpid()}"
    work.mkdir()
    try:
        scorer = Scorer(root, task["artifact"], command, args.timeout, time.monotonic() + args.seconds)
        scorer.copy(work / "0")
        current, said = scorer.score(text)
        if current is None:
            sys.exit(f"the current candidate could not be scored, so nothing was tried:\n{said}")
        jobs = max(1, min(args.jobs, len(rows)))
        for n in range(1, jobs):
            scorer.copy(work / str(n))
        with ThreadPoolExecutor(jobs) as pool:
            results = list(pool.map(lambda row: scorer.score(fill(text, places, row)), rows))
    finally:
        shutil.rmtree(work, ignore_errors=True)

    valid = [(score, row) for (score, _), row in zip(results, rows) if score is not None]
    unfinished = sum(said == "no time left" for _, said in results)
    broken = [
        (row, said) for (score, said), row in zip(results, rows) if score is None and said != "no time left"
    ]
    valid.sort(key=lambda item: item[0] if task["metric"] == "min" else -item[0])

    def show(row):
        return " ".join(f"{place[0]}@{place[1]}={value}" for place, value in zip(places, row))

    print(f"current: {current:g}")
    print(f"tried {len(rows) - unfinished} of {total} combinations, {len(broken)} not valid")
    for score, row in valid[:5]:
        print(f"{score:g}  {show(row)}")
    if broken and not valid:
        print(f"first failure, {show(broken[0][0])}:\n{broken[0][1]}")
    if valid and better(valid[0][0], current):
        fresh = path.with_name(path.name + ".tuned")
        fresh.write_text(fill(text, places, valid[0][1]))
        os.replace(str(fresh), str(path))
        print(f"wrote the best into {task['artifact']}: {current:g} -> {valid[0][0]:g}")
    else:
        print(f"no combination beats the current one. {task['artifact']} is unchanged")


if __name__ == "__main__":
    main()
