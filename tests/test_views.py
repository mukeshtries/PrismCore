"""What each role sees: the complete task, who owns each candidate, and only the listed candidate fields."""

import re
import tempfile
import unittest
from dataclasses import dataclass, replace
from pathlib import Path

from prismcore.config import Config
from prismcore.evaluation.task import Task, load
from prismcore.orchestration.search import Candidate, Track, decide
from prismcore.providers.scripted import Scripted
from prismcore.runtime.engine import Run, audit
from prismcore.workers.worker import Context, Worker
from prismtrace.serialization import parse
from prismtrace.storage import Store
from tests import EXAMPLES
from tests.support import decisions, edit, offline, records, reply, workspaces
from tests.test_workspace import Lines

WAY = re.compile(r"WAY<[\d.]*>")
WORKER = {"id", "score", "status", "summary", "change", "owner"}
RECEIVER = {"id", "score", "status", "summary", "change", "author", "direction", "slot", "gain"}


def way(name):
    return {key: f"{key} WAY<{name}>" for key in ("representation", "construction", "improvement")}


def candidate(name, score, code=None):
    text = code or f"{score}\ncode of {name}\n"
    return Candidate(f"{name}:1", text, score, name, way(name), f"summary {name}", f"change {name}", [])


def kernel(root):
    """The kernel task file over a stand-in checkout, so this needs no download."""
    (root / "tests").mkdir(parents=True)
    (root / "perf_takehome.py").write_text("100\nINITIAL ARTIFACT\n")
    for name in ("problem.py", "tests/frozen_problem.py", "tests/submission_tests.py"):
        (root / name).write_text(f"CONTENT OF {name}\nmachine = {{'cores': 1}}\n")
    return load(EXAMPLES / "kernel" / "task.json", {"KERNEL_TAKEHOME": str(root)})[0]


def routes():
    """A second task with its own names. Its statement file holds what could break a template or a fence."""
    support = {
        "docs/rules.md": "CONTENT OF docs/rules.md\n```\n{public_task} {0} }}{\n````\nlast rule",
        "map.csv": "CONTENT OF map.csv\n1,2\n",
        "check.py": "CONTENT OF check.py\n",
    }
    return Task(
        "Shorten the route. docs/rules.md and map.csv define it.",
        "100\nINITIAL ARTIFACT\n",
        "min",
        [0],
        artifact="route.txt",
        support=support,
        statement=["docs/rules.md", "map.csv"],
    )


class Views(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_every_role_of_two_tasks(self):
        for name, task in (("kernel", kernel(self.root / "checkout")), ("routes", routes())):
            with self.subTest(name):
                self.check(name, task)

    def check(self, name, task):
        def script(req, work, cancel):
            if not req.agent:
                prefix = "" if req.role == "root" else req.actor + "."
                return reply({"directions": [way(f"{prefix}{n}") for n in (1, 2)]})
            if req.role == "receiver":
                offers = records(work)
                best = min(offers, key=lambda slot: (offers[slot]["score"], slot))
                return reply(decisions({s: "combine" if s == best else "ignore" for s in offers}, "NOTE"))
            value = float((work / req.artifact).read_text().splitlines()[0])
            step = sum(map(int, req.actor.split(".")))
            return edit(req, work, f"{value - step}\nby {req.actor}:{req.round}\n")

        cfg = offline(k=2, depth=2, rounds=3, schedule="rounds", levels={1: [1], 2: [2]})
        path = self.root / name
        report = Run(path, cfg, task, Scripted(script=script), scorer=Lines()).execute()
        self.assertEqual((report["stop"], report["failed_attempts"]), ("rounds", 0))
        self.assertEqual(report, audit(path))
        store = Store(path)

        declared = {file: task.support[file] for file in task.statement}
        self.assertTrue(declared and set(declared) < set(task.support))
        for role in ("root", "group"):
            for call in workspaces(store, role):
                self.assertEqual((call["files"], call["agent"]), ({}, False))
                self.assertIn(task.public, call["prompt"])
                for file, text in task.support.items():
                    self.assertEqual(text in call["prompt"], file in declared, file)
                self.assertNotIn("INITIAL ARTIFACT", call["prompt"])
                self.assertNotRegex(call["prompt"], r"score\W+\d")
                own = {f"WAY<{call['actor']}>"} if role == "group" else set()
                self.assertEqual(set(WAY.findall(call["prompt"])), own)

        owners = set()
        for role in ("worker", "receiver"):
            for call in workspaces(store, role):
                files, prompt = call["files"], call["prompt"]
                for file, text in task.support.items():
                    self.assertEqual(files[file], text)
                    self.assertIn(f"`{file}`", prompt)
                    self.assertNotIn(text, prompt)
                if role == "receiver":
                    continue
                seen = set(WAY.findall(prompt + "".join(files.values())))
                self.assertEqual(seen, {f"WAY<{call['actor']}>"})
                self.assertNotIn("from another track", prompt)
                if call["reference"]:
                    owners.add(parse(files["reference/record.json"])["owner"])
        # Combinations started from both sides, so neither label was tested in vain.
        self.assertEqual(owners, {"OURS", "OFFER"})

    def combined(self, actions, batch, metric="min"):
        """The worker request that follows one receiver batch on a track whose best scores 50."""
        task = routes()
        track = Track("1.1", way("1.1"), candidate("1.1", 50))
        self.assertEqual(decide(track, batch, decisions(actions, "Move X."), metric), "combine")
        request, start, reference, note = Worker(Context(task)).assignment(track, {})
        self.assertEqual(note, "Move X.")
        self.assertEqual(request.files["route.txt"], start.artifact)
        self.assertEqual(request.files["reference/route.txt"], reference.artifact)
        row = parse(request.files["reference/record.json"])
        self.assertEqual((set(row), row["id"]), (WORKER, reference.id))
        self.assertIn("Move X.", request.prompt)
        self.assertEqual(set(WAY.findall(request.prompt + "".join(request.files.values()))), {"WAY<1.1>"})
        # The prompt names one owner for each file, and the reference's record agrees.
        named = dict(re.findall(r"^- `((?:reference/)?route\.txt)` is (OURS|OFFER)\b", request.prompt, re.M))
        self.assertEqual(set(named), {"route.txt", "reference/route.txt"})
        self.assertEqual(named["reference/route.txt"], row["owner"])
        return start.id, reference.id, named["route.txt"], named["reference/route.txt"]

    def test_labels_follow_the_decision(self):
        ours, offer = ("1.1:1", "1.2:1")
        for metric, score, starts_from_offer in (
            ("min", 40, True),
            ("min", 60, False),
            ("min", 50, False),
            ("max", 60, True),
            ("max", 40, False),
        ):
            with self.subTest(metric=metric, score=score):
                batch = {"1.2": candidate("1.2", score)}
                expected = (
                    (offer, ours, "OFFER", "OURS") if starts_from_offer else (ours, offer, "OURS", "OFFER")
                )
                self.assertEqual(self.combined({"1.2": "combine"}, batch, metric), expected)

    def test_an_adopted_candidate_is_ours(self):
        actions = {"1.2": "adopt", "2.1": "combine"}
        for offered, expected in (
            (45, ("1.2:1", "2.1:1", "OURS", "OFFER")),
            (30, ("2.1:1", "1.2:1", "OFFER", "OURS")),
        ):
            with self.subTest(offered=offered):
                batch = {"1.2": candidate("1.2", 40), "2.1": candidate("2.1", offered)}
                self.assertEqual(self.combined(actions, batch), expected)

    def test_every_worker_prompt_is_one_instruction(self):
        worker = Worker(Context(routes()))
        combining = Track("1.1", way("1.1"), candidate("1.1", 50))
        decide(combining, {"1.2": candidate("1.2", 40)}, decisions({"1.2": "combine"}, "Move X."), "min")
        for name, track, expected in (
            ("ordinary", Track("1.1", way("1.1"), candidate("1.1", 50)), "- Representation: "),
            ("combination", combining, "# Combination"),
            ("no direction", Track("1", None, candidate("1", 50)), "None. The task statement is your only"),
        ):
            with self.subTest(name):
                prompt = worker.assignment(track, {})[0].prompt
                self.assertIn(expected, prompt)
                self.assertEqual("# Combination" in prompt, name == "combination")
                self.assertNotRegex(prompt, r"\{\w*\}")
                first = "Produce the best-scoring valid version of `route.txt` that you can. "
                self.assertTrue(prompt.startswith(first + "For this task, lower scores are better.\n"))
                # Only an assigned direction is explained.
                self.assertEqual("This is your track's approach." in prompt, name != "no direction")
                self.assertIn("the file may already hold its unfinished edits", prompt)
                # How long a round lasts is the run's decision, so the prompt says nothing about it.
                self.assertNotRegex(prompt, r"(?i)keep going|later round, so|stopped after|commands and file")
                self.assertIn("must be correct under the task's rules", prompt)
                self.assertNotRegex(
                    prompt, r"(?i)one idea|tune (it|them) once|\b(two|three) tries|once and stop"
                )
                self.assertIn('add `--score "COMMAND"`', prompt)
                self.assertIn("- `route.txt`: 2 lines", prompt)
                self.assertEqual("- `reference/route.txt`: 2 lines" in prompt, name == "combination")
        scored = Context(replace(routes(), score=["python3", "check.py"]))
        self.assertIn(
            "It scores with `python3 check.py`.",
            scored.worker(combining, combining.best).prompt,
        )
        for score in ([], "check.py", [1], [""]):
            with self.assertRaisesRegex(ValueError, "score"):
                replace(routes(), score=score)

    def test_the_receiver_prompt_informs_without_deciding(self):
        track = Track("1.1", way("1.1"), candidate("1.1", 50))
        batch = {"1.2": candidate("1.2", 40), "2.1": candidate("2.1", 60)}
        prompt = Context(routes()).receiver(track, batch, "min", {}).prompt
        self.assertIn("Slots: 1.2, 2.1\n", prompt)
        self.assertNotRegex(prompt, r"\{\w*\}")
        self.assertIn("Starting candidate if combined: 1.2 OFFER, 2.1 OURS\n", prompt)
        self.assertIn("lower scores are better", prompt)
        self.assertIn("are final, so they need no new measurement", prompt)
        self.assertIn("Nothing you edit here is kept.", prompt)
        self.assertIn("At most one slot can be combined.", prompt)
        self.assertNotIn("You may run commands", prompt)
        self.assertNotIn("seen this candidate", prompt)

    def test_records_hold_only_listed_fields(self):
        @dataclass(frozen=True)
        class Wider(Candidate):
            private: str = "NEW FIELD"

        def wider(name, score):
            return Wider(**vars(candidate(name, score)))

        context = Context(routes())
        track = Track("1.1", way("1.1"), wider("1.1", 50))
        track.record(wider("1.2", 45), "min", imported=True)
        batch = {"2.1": wider("2.1", 40)}
        receiver = context.receiver(track, batch, "min", {})
        self.assertEqual(set(parse(receiver.files["offers/2.1/record.json"])), RECEIVER)
        self.assertEqual(set(parse(receiver.files["best/record.json"])), RECEIVER - {"slot"})
        self.assertIn("OURS", receiver.prompt)
        self.assertIn("OFFER", receiver.prompt)
        decide(track, batch, decisions({"2.1": "combine"}), "min")
        worker = Worker(context).assignment(track, {})[0]
        self.assertEqual(set(parse(worker.files["reference/record.json"])), WORKER)
        for line in worker.files["context/attempts.jsonl"].splitlines():
            self.assertLessEqual(set(parse(line)), WORKER)
        for request in (receiver, worker):
            self.assertNotIn("NEW FIELD", request.prompt + "".join(request.files.values()))

    def test_undeclared_statement_files_fail_before_any_call(self):
        calls = []

        def script(req, work, cancel):
            calls.append(req)

        def start(name, cfg, task):
            return Run(self.root / name, cfg, task, Scripted(script=script), scorer=Lines()).execute()

        tree = offline(k=2, depth=1, rounds=1, schedule="off")
        undeclared = replace(routes(), statement=None)
        with self.assertRaisesRegex(ValueError, "statement"):
            start("undeclared", tree, undeclared)
        self.assertEqual(calls, [])
        self.assertFalse((self.root / "undeclared").exists())
        # A run without orchestrators has no role that needs the declaration.
        self.assertEqual(start("solo", Config.profile("solo", rounds=1), undeclared)["stop"], "rounds")
        # An empty list is a declaration: the statement stands on its own.
        self.assertEqual(start("empty", tree, replace(routes(), statement=[]))["stop"], "rounds")
        root = next(req for req in calls if req.role == "root")
        self.assertNotIn("CONTENT OF", root.prompt)
        for statement in (["missing.md"], ["map.csv", "map.csv"], "map.csv", [1]):
            with self.assertRaisesRegex(ValueError, "statement"):
                replace(routes(), statement=statement)


if __name__ == "__main__":
    unittest.main()
