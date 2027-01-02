"""The shape of one worker round: its step limit, the tuning script and the outline."""

import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from prismcore.config import Config
from prismcore.evaluation.task import demo, load
from prismcore.providers.base import Reply
from prismcore.providers.claude import Claude
from prismcore.providers.codex import Codex
from prismcore.providers.cursor import Cursor
from prismcore.providers.scripted import Scripted
from prismcore.runtime.engine import METHODS, Run, audit
from prismcore.workers.outline import outline
from prismcore.workers.worker import TUNE, TUNER, TUNING
from prismtrace.storage import Store
from tests import EXAMPLES
from tests.support import PYTHON, edit, live, stub, workspaces
from tests.test_workspace import Lines

STEP_LIMIT = 12

# An agent that makes COUNT steps. It then ends its turn, or goes on working when it is past the limit.
STEPPER = """
import time
sys.stdin.read()
def tell(**event):
    print(json.dumps(event), flush=True)
tell(type='thread.started', thread_id='example')
tell(type='turn.started')
for n in range(COUNT):
    item = dict(id=f'i{n}', type='command_execution', command='true')
    tell(type='item.started', item=dict(item, status='in_progress'))
    if n == 0:
        pathlib.Path('candidate.json').write_text('[5,5,2]')
    tell(type='item.completed', item=dict(item, aggregated_output='', exit_code=0, status='completed'))
tell(type='item.completed', item=dict(id='r', type='reasoning', text='thinking is not a step'))
if COUNT > LIMIT:
    time.sleep(60)
tell(type='item.completed', item=dict(id='m', type='agent_message', text=json.dumps(dict(summary='s', change='c'))))
tell(type='turn.completed', usage=dict(input_tokens=50, output_tokens=50))
"""


class Temporary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()


class Steps(Temporary):
    def run_steps(self, count):
        provider = stub(self.root, f"COUNT, LIMIT = {count}, {STEP_LIMIT}\n" + STEPPER)
        path = self.root / f"run-{count}"
        report = Run(path, live(round_steps=STEP_LIMIT), demo(), provider).execute()
        self.assertEqual(report, audit(path))
        (answer,) = [
            Store(path).get(row["args"]["response"]) for op, row in Store(path).read() if op == "reply"
        ]
        return report, answer

    def test_a_round_may_use_its_last_step_and_then_answer(self):
        report, answer = self.run_steps(STEP_LIMIT)
        self.assertEqual((answer["fault"], answer["body"]), ("", dict(summary="s", change="c")))
        self.assertEqual((report["usage"]["reported"], report["usage"]["estimated"]), (100, 0))

    def test_a_round_past_the_limit_is_cut_off_and_scored(self):
        report, answer = self.run_steps(STEP_LIMIT + 1)
        self.assertEqual((answer["fault"], answer["error"]), ("steps", f"stopped after {STEP_LIMIT} steps"))
        self.assertLess(answer["duration"], 30)
        self.assertEqual((report["stop"], report["held"], report["failed_attempts"]), ("rounds", [], 0))
        self.assertEqual(report["winner"]["artifact"], "[5,5,2]")
        # The next round reads why this one has no summary of its own.
        self.assertEqual(report["winner"]["summary"], f"stopped after {STEP_LIMIT} steps")
        # The CLI never reported what it used, so the charge is an estimate and not zero.
        self.assertGreater(report["usage"]["estimated"], 0)

    def test_every_adapter_counts_commands_and_edits_only(self):
        def rows(*events):
            return "".join(json.dumps(event) + "\n" for event in events).encode()

        def codex(n, kind):
            return dict(type="item.started", item=dict(id=f"i{n}", type=kind))

        def claude(n, kind):
            block = dict(type=kind, id=f"t{n}", name="Bash", input=dict(command="ls"), text="x")
            return dict(type="assistant", message=dict(id=f"m{n}", model="m", content=[block]))

        def cursor(n, kind):
            call = dict(type="tool_call", subtype="started", call_id=f"c{n}")
            return call | dict(tool_call=dict(shellToolCall=dict(args=dict(command="ls"))))

        for provider, event, step, other in (
            (Codex("m", "high"), codex, "command_execution", codex(9, "reasoning")),
            (Claude("m", "high"), claude, "tool_use", claude(9, "text")),
            (Cursor("m", "high"), cursor, "", dict(type="thinking", text="x")),
        ):
            with self.subTest(type(provider).__name__):
                beyond = provider.beyond(2)
                two = rows(event(1, step), event(2, step), other, dict(type="something.new"))
                self.assertFalse(beyond(two))
                third = rows(event(3, step))
                self.assertFalse(beyond(two + third[:-1]), "an unfinished line is not read")
                self.assertTrue(beyond(two + third))
                self.assertIsNone(provider.beyond(None))

    def test_the_run_sets_the_limit_and_only_for_workers(self):
        for limit in (7, None):
            with self.subTest(limit=limit):
                seen = set()

                def script(req, work, cancel):
                    seen.add((req.role, req.steps))
                    self.assertNotIn(f"{limit} commands", req.prompt)

                cfg = Config.profile("custom", k=2, depth=1, rounds=2, schedule="rounds", round_steps=limit)
                cfg = replace(cfg, levels={1: [1]})
                Run(self.root / str(limit), cfg, demo(), Scripted(script=script)).execute()
                self.assertEqual(seen, {("root", None), ("worker", limit), ("receiver", None)})

    def test_the_adaptive_method_continues_a_round_that_was_cut_off(self):
        def script(req, work, cancel):
            if req.role == "worker" and req.round == 1:
                # One changed line of many, which alone would not start a branch.
                edit(req, work, "120\n" + "same\n" * 50)
                return Reply(error=f"stopped after {STEP_LIMIT} steps", fault="steps")
            if req.role == "worker":
                return edit(req, work, "80\n")

        task = replace(demo(), initial="100\n" + "same\n" * 50, artifact="a.txt", score=None)
        cfg = Config.profile(
            "adaptive", k=1, depth=0, rounds=2, recon=False, directions=False, schedule="off"
        )
        path = self.root / "run"
        report = Run(path, cfg, task, Scripted(script=script), scorer=Lines()).execute()
        self.assertEqual(report, audit(path))
        second = workspaces(Store(path))[1]
        self.assertEqual(second["parent"], "solo:1")
        self.assertIn("# Active Branch", second["prompt"])
        self.assertIn(f"stopped after {STEP_LIMIT} steps", second["files"]["context/attempts.jsonl"])


CODE = """width = 8
bias = 0
shape = [width, 3]
if width == 8:
    pass


def build(width=1, fast=False):
    return width


print(build(width=5))
"""
# The score is lowest at width 6 and bias -1. A bias of 2 is not valid.
SCORE = """
import re, sys
text = open('candidate.py').read()
width = int(re.findall(r'width=(\\d+)', text)[-1])
bias = int(re.search(r'bias = (\\S+)', text)[1])
if bias == 2:
    sys.exit('bias 2 breaks it')
print('some output')
print((width - 6) ** 2 + (bias + 1) ** 2 + 1)
"""


class Tuning(Temporary):
    def setUp(self):
        super().setUp()
        self.file = self.root / "candidate.py"
        self.file.write_text(CODE)
        (self.root / "score.py").write_text(SCORE)
        (self.root / "context").mkdir()
        (self.root / TUNER).write_text(TUNE)
        self.configure()

    def configure(self, metric="min", score=(PYTHON, "score.py")):
        settings = dict(artifact="candidate.py", metric=metric, score=score and list(score))
        (self.root / TUNING).write_text(json.dumps(settings))

    def tune(self, *arguments, status=0):
        done = subprocess.run(
            [PYTHON, TUNER, *arguments], cwd=self.root, capture_output=True, text=True, timeout=60
        )
        self.assertEqual(done.returncode, status, done.stdout + done.stderr)
        # Nothing of a search stays behind.
        scratch = self.root / ".tmp"
        self.assertEqual(list(scratch.iterdir()) if scratch.exists() else [], [])
        return done.stdout + done.stderr

    def test_it_lists_the_settings(self):
        self.assertEqual(
            self.tune().split(), ["width@1=8", "bias@2=0", "width@8=1", "fast@8=False", "width@12=5"]
        )
        self.assertEqual(self.file.read_text(), CODE)

    def test_it_writes_the_best_of_all_combinations(self):
        said = self.tune("width=4:9", "bias=-2:2")
        self.assertIn("current: 3", said)
        self.assertIn("tried 30 of 30 combinations, 6 not valid", said)
        self.assertIn("1  width@12=6 bias@2=-1", said)
        # A name given in several places means the last one, and the output says so.
        self.assertIn("width: using line 12. Also available: width@1, width@8", said)
        expected = CODE.replace("build(width=5)", "build(width=6)").replace("bias = 0", "bias = -1")
        self.assertEqual(self.file.read_text(), expected)

    def test_the_metric_decides_what_is_best(self):
        self.configure("max")
        self.tune("width@12=5,6,20")
        self.assertIn("build(width=20)", self.file.read_text())

    def test_a_worse_or_equal_result_changes_nothing(self):
        said = self.tune("width=5,7,9")
        self.assertIn("is unchanged", said)
        self.assertEqual(self.file.read_text(), CODE)

    def test_it_samples_when_there_are_too_many(self):
        said = self.tune("width=1:50", "bias=-50:1", "--trials", "12")
        self.assertIn("tried 12 of 2600 combinations", said)
        self.assertEqual(said, self.tune_again(said, "width=1:50", "bias=-50:1", "--trials", "12"))

    def tune_again(self, said, *arguments):
        self.file.write_text(CODE)
        return self.tune(*arguments)

    def test_it_stops_on_time_and_keeps_what_it_found(self):
        (self.root / "score.py").write_text("import time\ntime.sleep(0.4)\n" + SCORE)
        said = self.tune("width=6,7,8,9", "bias=-40:1", "--seconds", "3", "--jobs", "2")
        tried = int(said.split("tried ")[1].split()[0])
        self.assertTrue(0 < tried < 168, said)

    def test_mistakes_are_named(self):
        (self.root / "broken.py").write_text("raise SystemExit('no score today')")
        for arguments, problem in (
            (["depth=1,2"], "no setting 'depth'"),
            (["shape=1,2"], "no setting 'shape'"),
            (["width"], "not of the form"),
            (["width@8=1", "width@8=2"], "given twice"),
            (["width=6", "--score", f"{PYTHON} broken.py"], "no score today"),
        ):
            with self.subTest(arguments):
                self.assertIn(problem, self.tune(*arguments, status=1))
        self.configure(score=None)
        self.assertIn("--score", self.tune("width=6", status=1))
        self.assertEqual(self.file.read_text(), CODE)
        # A command of the worker's own serves a task that has none.
        self.assertIn("-> 2", self.tune("width=6", "--score", f"{PYTHON} score.py"))

    @unittest.skipUnless(os.environ.get("KERNEL_TAKEHOME"), "KERNEL_TAKEHOME is not set")
    def test_the_kernel_has_a_scoring_command(self):
        task = load(EXAMPLES / "kernel" / "task.json")[0]
        for name, text in {**task.support, task.artifact: task.initial}.items():
            (self.root / name).parent.mkdir(exist_ok=True)
            (self.root / name).write_text(text)
        done = subprocess.run(task.score, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(done.stdout.split(), ["147734"], done.stderr)
        broken = task.initial + "\n\nKernelBuilder.build_kernel = lambda self, *sizes: None\n"
        (self.root / task.artifact).write_text(broken)
        self.assertNotEqual(subprocess.run(task.score, cwd=self.root, capture_output=True).returncode, 0)


class Outline(unittest.TestCase):
    def test_python_and_braces(self):
        filler = "# padding\n" * 300
        code = "class A:\n    def b(self):\n        def c():\n            pass\n\n\ndef d():\n    pass\n"
        cpp = "#include <x>\nint solve(int n) {\n  if (n) {\n  }\n}\nstruct P {\n  int x;\n};\n"
        text = outline({"a.py": code + filler, "copy.py": code + filler, "b.cpp": cpp + "// x\n" * 500})
        for line in ("  - 1-4 class A", "    - 2-4 def b", "      - 3-4 def c", "  - 7-8 def d"):
            self.assertIn(line + "\n", text)
        self.assertIn("  - 2-5 int solve(int n)\n  - 6-8 struct P", text)
        self.assertIn("- `copy.py`: the same text as `a.py`", text)

    def test_what_cannot_be_described_is_only_measured(self):
        text = outline({"short.py": "def f(): pass\n", "bad.py": "def (\n" * 500, "data.csv": "1,2\n" * 900})
        self.assertIn("- `short.py`: 1 lines, 14 characters\n- `bad.py`", text)
        self.assertIn("It does not parse", text)
        self.assertTrue(text.endswith("- `data.csv`: 900 lines, 3600 characters"))

    def test_the_new_modules_identify_the_method(self):
        self.assertEqual((METHODS["outline"], METHODS["tune"]), ("workers/outline.py", "workers/tune.py"))


if __name__ == "__main__":
    unittest.main()
