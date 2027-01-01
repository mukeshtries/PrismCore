"""The FrontierCS and FrontierOR drivers. Small stand-in problems need no download.

With FRONTIERCS, or FRONTIEROR_DATA and FRONTIEROR_PYTHON, the starting programs run on the real data.
"""

import gzip
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from prismcore.evaluation import sandbox
from prismcore.evaluation.external import External
from prismcore.evaluation.task import load
from tests import EXAMPLES
from tests.support import PREFIX, PYTHON, nested_sandbox

TOOLS = Path("/Library/Developer/CommandLineTools")
CS = {"cs0": 70, "cs45": 15, "cs46": 15, "cs167": 150}
OR = ("martin", "wang", "wu", "roberti")

# A stand-in checker without testlib. The output must repeat the input's number.
CHECKER = r"""
#include <bits/stdc++.h>
#include "testlib.h"
int main(int argc, char** argv) {
    long long given = 0, found = -1;
    std::ifstream(argv[1]) >> given;
    std::ifstream(argv[2]) >> found;
    if (given == 13) return 3;
    if (found != given) { std::cerr << "wrong answer Ratio: 1.0"; return 1; }
    std::cerr << "points Ratio: " << given / 10.0 << " (cells=" << given << ", W=5, H=4, area=20)";
    return 7;
}
"""
ECHO = '#include "bits/stdc++.h"\nint main() { long long n; std::cin >> n; %s std::cout << n; }\n'


def driver(name):
    spec = importlib.util.spec_from_file_location(f"{name}_driver", EXAMPLES / name / "driver.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def change(task, edit):
    """A copy of a task file's evaluator with some settings changed."""
    spec = json.loads(json.dumps(task.evaluator))
    edit(spec)
    return spec


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def rows(self, result, *fields):
        return [tuple(row[field] for field in fields) for row in result.feedback]


@unittest.skipUnless(sandbox.supported() and nested_sandbox(), "needs the macOS sandbox")
@unittest.skipUnless((TOOLS / "usr/bin/clang++").exists(), "needs the Xcode command line tools")
class FrontierCS(Case):
    def task(self, inputs, measure="points", limits=None):
        """A task file like the real ones, over a stand-in checkout."""
        problem = self.root / "algorithmic/problems/0"
        (problem / "testdata").mkdir(parents=True)
        (self.root / "algorithmic/judge/include").mkdir(parents=True)
        (self.root / "algorithmic/judge/include/testlib.h").write_text("")
        (problem / "chk.cc").write_text(CHECKER)
        (problem / "statement.txt").write_text("Repeat the number.")
        for n, value in enumerate(inputs, 1):
            (problem / f"testdata/{n}.in").write_text(f"{value}\n")
            (problem / f"testdata/{n}.ans").write_text("")
        spec = json.loads((EXAMPLES / "frontiercs/cs0.json").read_text())
        entry = spec["evaluator"]["entry"]
        entry[entry.index("--data") + 1] = driver("frontiercs").data(problem)[1]
        entry[entry.index("--measure") + 1] = measure
        spec["evaluator"]["limits"] |= limits or {}
        spec["training"] = list(range(1, len(inputs) + 1))
        for section in (spec["evaluator"]["files"], spec["support"]):
            for name, value in section.items():
                path = value["file"] if isinstance(value, dict) else value
                if not path.startswith("$"):
                    path = str(EXAMPLES / "frontiercs" / path)
                section[name] = {"file": path} if isinstance(value, dict) else path
        spec["initial"] = ECHO % ""
        file = self.root / "task.json"
        file.write_text(json.dumps(spec))
        task, sources = load(file, {"FRONTIERCS": str(self.root)})
        return task, External(task, sources)

    def test_points_density_and_failures(self):
        task, scorer = self.task([5, 9, 2])
        result = scorer.score(task.initial, task.training)
        self.assertEqual((result.status, round(result.score, 6)), ("ok", round(1.6 / 3, 6)))
        self.assertEqual(self.rows(result, "status", "score"), [("ok", 0.5), ("ok", 0.9), ("ok", 0.2)])
        # Each case fails alone. A message cannot pass as a score when the checker rejects the output.
        for body, status in (
            ("if (n == 9) n = 1;", "wrong_answer"),
            ("if (n == 9) abort();", "crash"),
            ("if (n == 9) for (volatile int i = 0;; i = i + 1);", "timeout"),
            ('if (n == 9 && !std::ifstream("/etc/hosts").good()) abort();', "crash"),
        ):
            with self.subTest(status=status, body=body):
                result = scorer.score(ECHO % body, task.training)
                self.assertEqual(
                    self.rows(result, "status", "score"), [("ok", 0.5), (status, 0), ("ok", 0.2)]
                )
        result = scorer.score("int main() { return nothing; }", task.training)
        self.assertEqual((result.status, result.score), ("invalid_output", 0))
        self.assertIn("does not compile", result.feedback[0]["feedback"])

    def test_density_is_cells_over_area(self):
        task, scorer = self.task([5, 10], "density")
        self.assertEqual(scorer.score(task.initial, task.training).score, (0.25 + 0.5) / 2)

    def test_other_data_or_a_broken_checker_is_not_the_candidates_failure(self):
        task, scorer = self.task([5, 13])
        self.assertEqual(scorer.score(task.initial, task.training).status, "infrastructure")
        (self.root / "algorithmic/problems/0/testdata/1.in").write_text("6\n")
        result = scorer.score(task.initial, task.training)
        self.assertEqual((result.status, result.score), ("infrastructure", None))
        self.assertIn("not the expected ones", result.diagnostic)


# A stand-in checker: feasible when the objective is at least 100.
FEASIBLE = """
import argparse, json
cli = argparse.ArgumentParser()
for name in ("instance_path", "solution_path", "result_path"):
    cli.add_argument("--" + name)
args = cli.parse_args()
good = json.load(open(args.solution_path))["objective_value"] >= json.load(open(args.instance_path))["least"]
json.dump(dict(feasible=good, violations=[] if good else ["too low"]), open(args.result_path, "w"))
"""
SOLVE = """
import argparse, json, os, sys, time
cli = argparse.ArgumentParser()
for name in ("instance_path", "solution_path", "time_limit"):
    cli.add_argument("--" + name)
args = cli.parse_args()
least = json.load(open(args.instance_path))["least"]
def write(value):
    json.dump(dict(objective_value=value), open(args.solution_path, "w"))
"""


class FrontierOR(Case):
    def test_the_score_follows_the_benchmark(self):
        points = driver("frontieror").points
        for objective, seconds, expected in (
            (100, 0, 2.0),  # As good as the reference, at once.
            (100, 360, 1.9),
            (101, 3600, 0.99),  # On the boundary the speed term still counts.
            (101.1, 0, 0.989),
            (150, 0, 0.5),
            (250, 0, 0.0),
            (90, 1800, 1.6),  # Better than the reference.
        ):
            with self.subTest(objective=objective, seconds=seconds):
                self.assertAlmostEqual(points(objective, seconds, (100, 3600))[0], expected)

    def test_solver_packages_are_found_wherever_they_are_imported(self):
        solver = driver("frontieror").solver
        for source in (
            "import gurobipy as gp",
            "import numpy, scipy.optimize",
            "def f():\n    from ortools.sat.python import cp_model",
            "import importlib\nimportlib.import_module('highspy')",
            "__import__('pulp')",
        ):
            self.assertIsNotNone(solver(source), source)
        for source in ("import numpy as np", "# import gurobipy", "text = 'scipy'", "not python"):
            self.assertIsNone(solver(source), source)

    @unittest.skipUnless(sandbox.supported() and nested_sandbox(), "needs the macOS sandbox")
    def test_each_instance_is_run_and_checked(self):
        data = self.root / "tasks/roberti2015"
        (data / "instance").mkdir(parents=True)
        (self.root / "metadata").mkdir()
        rows = ["task_id,instance,objective_value,runtime,feasible,status,time_limit,solution_path"]
        for n in range(1, 6):
            (data / f"instance/large_instance_{n}.json").write_text(json.dumps(dict(least=100)))
            rows.append(f"roberti2015,large_{n},100,3601,True,incumbent,3600,x")
        with gzip.open(self.root / "metadata/gurobi_references.csv.gz", "wt") as file:
            file.write("\n".join(rows) + "\n")
        (data / "instance/tiny_instance.json").write_text("{}")
        for name in ("problem_description.txt", "instance_schema.json", "solution_schema.json"):
            (data / name).write_text(name)
        (data / "feasibility_check.py").write_text(FEASIBLE)
        link = self.root / "python"
        (link / "bin").mkdir(parents=True)
        (link / "bin/python").symlink_to(PYTHON)
        variables = dict(FRONTIEROR_DATA=str(self.root), FRONTIEROR_PYTHON=str(link))
        task, sources = load(EXAMPLES / "frontieror/roberti.json", variables)
        self.assertEqual((task.repeats, len(task.training), task.toolchain[1]), (5, 5, PREFIX))
        spec = change(task, lambda spec: spec["limits"].update(time=2, cpu=2))
        task = type(task)(**(vars(task) | dict(evaluator=spec, training=["large_1"])))
        scorer = External(task, sources)
        for body, status, low, high in (
            ("write(150)", "ok", 0.5, 0.5),
            ("write(least)", "ok", 1.99, 2),
            ("write(99)", "wrong_answer", 0, 0),
            ("pass", "invalid_output", 0, 0),
            ("open(args.solution_path, 'w').write('{')", "invalid_output", 0, 0),
            ("write(float('nan'))", "invalid_output", 0, 0),
            ("os.symlink('instance.json', args.solution_path)", "invalid_output", 0, 0),
            ("sys.exit(1)", "crash", 0, 0),
            ("time.sleep(9)", "timeout", 0, 0),
            # A finished file counts even when the program had to be stopped.
            ("write(150); time.sleep(9)", "ok", 0.5, 0.5),
            ("import gurobipy", "invalid_output", 0, 0),
        ):
            with self.subTest(body):
                (row,) = scorer.score(SOLVE + body, task.training).feedback
                self.assertEqual(row["status"], status, row)
                self.assertTrue(low <= row["score"] <= high, row)


@unittest.skipUnless(sandbox.supported() and nested_sandbox(), "needs the macOS sandbox")
class RealData(unittest.TestCase):
    """The starting programs score on every real test case."""

    def score(self, name):
        task, sources = load(EXAMPLES / f"{name}.json")
        result = External(task, sources).score(task.initial, task.training)
        self.assertEqual({row["status"] for row in result.feedback}, {"ok"}, result)
        self.assertEqual((result.status, len(result.feedback)), ("ok", len(task.training)))
        return task, result.score

    @unittest.skipUnless(os.environ.get("FRONTIERCS"), "needs FRONTIERCS")
    def test_frontiercs(self):
        for name, cases in CS.items():
            with self.subTest(name):
                task, score = self.score(f"frontiercs/{name}")
                self.assertEqual(len(task.training), cases)
                self.assertTrue(0 < score < 1)

    @unittest.skipUnless(
        os.environ.get("FRONTIEROR_DATA") and os.environ.get("FRONTIEROR_PYTHON"), "needs FrontierOR"
    )
    def test_frontieror(self):
        for name in OR:
            with self.subTest(name):
                task, score = self.score(f"frontieror/{name}")
                self.assertTrue(0 <= score < 1)
                done = subprocess.run(task.evaluator["check"], capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
