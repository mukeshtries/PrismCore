"""What each role sees: the complete task, who owns each candidate, and only the listed candidate fields."""

import re
import tempfile
import unittest
from dataclasses import dataclass, replace
from pathlib import Path

from prismcore.evaluation.task import Task, load
from prismcore.orchestration.policy import EXPLORE, OPTIMIZE, Policy, SpeculativeBranch
from prismcore.orchestration.search import Candidate, Track, decide
from prismcore.providers.scripted import Scripted
from prismcore.runtime.engine import Run, audit
from prismcore.workers.worker import Context, Worker
from prismtrace.serialization import parse
from prismtrace.storage import Store
from tests import EXAMPLES
from tests.support import decisions, edit, offline, records, reply, rounds, workspaces
from tests.test_workspace import Lines

WAY = re.compile(r"WAY<[\d.]*>")
WORKER = {"id", "kind", "score", "status", "summary", "change", "owner"}
RECEIVER = {"id", "score", "status", "summary", "change", "author", "direction", "slot", "gain"}


def way(name):
    return {key: f"{key} WAY<{name}>" for key in ("representation", "construction", "improvement")}


def candidate(name, score, code=None):
    text = code or f"{score}\ncode of {name}\n"
    return Candidate(f"{name}:1", text, score, name, way(name), f"summary {name}", f"change {name}", [])


def assigned(context, track, kind=EXPLORE, policy=None):
    """The request of the track's next round, and the two candidates it is about."""
    return Worker(context).assignment(track, {}, policy or Policy(offline(), "min"), kind)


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
            if req.role == "recon":
                return None
            if not req.agent:
                prefix = "" if req.role == "root" else req.actor + "."
                return reply({"directions": [way(f"{prefix}{n}") for n in (1, 2)]})
            if req.role == "receiver":
                offers = records(work)
                best = min(offers, key=lambda slot: (offers[slot]["score"], slot))
                return reply(decisions({s: "combine" if s == best else "ignore" for s in offers}, "NOTE"))
            value = float((work / req.artifact).read_text().splitlines()[0])
            # Only 2.2 goes on gaining, so the other tracks look at its idea and combine it.
            step = sum(map(int, req.actor.split("."))) if req.round == 1 or req.actor == "2.2" else 0
            return edit(req, work, f"{value - step}\nby {req.actor}:{req.round}\n")

        cfg = offline(k=2, depth=2, stall_rounds=99, combine_grace=0, speculative_grace=0)
        path = self.root / name
        with rounds(5):
            report = Run(path, cfg, task, Scripted(script=script), scorer=Lines()).execute()
        self.assertEqual(report["failed_attempts"], 0)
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
        request, start, reference = assigned(Context(task), track)
        self.assertEqual(request.files["reference/note.md"], "Move X.")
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

    def test_a_version_taken_over_in_a_redirect_is_ours(self):
        track = Track("1.1", way("1.1"), candidate("1.1", 50))
        track.record(candidate("1.2", 40), "min", imported=True)
        decide(track, {"2.1": candidate("2.1", 45)}, decisions({"2.1": "combine"}), "min")
        request, start, reference = assigned(Context(routes()), track)
        self.assertEqual((start.id, reference.id), ("1.2:1", "2.1:1"))
        self.assertIn("- `route.txt` is OURS, your track's best candidate.", request.prompt)

    def test_an_explore_prompt_is_about_one_idea(self):
        combining, branching = (Track("1.1", way("1.1"), candidate("1.1", 50)) for _ in range(2))
        decide(combining, {"1.2": candidate("1.2", 40)}, decisions({"1.2": "combine"}, "Move X."), "min")
        policy = Policy(offline(), "min")
        policy.speculative["1.1"] = SpeculativeBranch(
            candidate("1.1", 60, "60\nhalf\n"), 2, "rewrite", "1.1:1"
        )
        new = "Choose one new idea: a single change that you can state in one sentence."
        for name, track, policy, direction, idea in (
            ("new", Track("1.1", way("1.1"), candidate("1.1", 50)), None, "- Representation: ", new),
            ("no direction", Track("1", None, candidate("1", 50)), None, "None. The task statement is", new),
            ("combination", combining, None, "- Representation: ", "combine these two candidates into one"),
            ("branch", branching, policy, "- Representation: ", "continue the unfinished rewrite"),
        ):
            with self.subTest(name):
                prompt = assigned(Context(routes()), track, policy=policy)[0].prompt
                first = "Try one idea that could make `route.txt` score better, and then stop. "
                self.assertTrue(prompt.startswith(first + "For this task, lower scores are better.\n"))
                self.assertIn(direction, prompt)
                # Every round has exactly one idea: a new one, or one that was chosen for it.
                self.assertIn(idea, prompt)
                self.assertEqual(new in prompt, idea == new)
                self.assertEqual(prompt.count("Your idea is already chosen: "), idea != new)
                self.assertRegex(prompt, r"(?i)one idea")
                self.assertIn("you may fix this idea and nothing else", prompt)
                self.assertIn("Give up after about three failed attempts.", prompt)
                self.assertIn("Stop, whether the result is better or worse", prompt)
                self.assertIn("Never start a second idea", prompt)
                self.assertNotRegex(prompt, r"\{\w*\}")
                # Only an assigned direction is explained.
                self.assertEqual("This is your track's approach." in prompt, name != "no direction")
                self.assertIn("- `route.txt`: 2 lines", prompt)
                self.assertEqual("- `reference/route.txt`: 2 lines" in prompt, name == "combination")
                self.common(prompt)

    def test_an_optimize_prompt_is_five_loops_on_the_best_version(self):
        best = replace(candidate("1.1", 50), session="saved")
        track = Track("1.1", way("1.1"), best)
        request, parent, reference = assigned(Context(routes()), track, OPTIMIZE)
        self.assertEqual((request.kind, request.session), (OPTIMIZE, "saved"))
        self.assertEqual((parent, reference), (best, None))
        self.assertEqual(request.files["route.txt"], best.artifact)
        prompt = request.prompt
        self.assertTrue(prompt.startswith("Improve your own version of `route.txt` in exactly 5 small loops"))
        for part in (
            "Then do this exactly 5 times:",
            "1. Make one change to the version you have.",
            "If the score is better, keep the change. If it is equal or worse",
            "undo it completely",
            "After loop 5, stop",
            "(`1.1:1`), with an official score of 50",
            "the 5 loops in order, each with the change, its score, and whether you kept or undid it",
        ):
            self.assertIn(part, prompt)
        self.assertNotRegex(prompt, r"\{\w*\}")
        # The agent already knows its direction, and a new idea is not its task.
        self.assertNotRegex(prompt, r"(?i)WAY<|new idea|one idea")
        self.common(prompt)

    def common(self, prompt):
        """What both kinds of round are told."""
        self.assertIn(routes().public, prompt)
        self.assertIn("must be correct under the task's rules", prompt)
        self.assertIn("gives it one official score", prompt)
        self.assertIn("Say what failed and why", prompt)
        self.assertIn("This task has no scoring command, so measure the score yourself", prompt)

    def test_both_kinds_name_the_scoring_command(self):
        scored = Context(replace(routes(), score=["python3", "check.py"]))
        track = Track("1.1", way("1.1"), candidate("1.1", 50))
        for kind in (EXPLORE, OPTIMIZE):
            prompt = assigned(scored, track, kind)[0].prompt
            self.assertIn("Run `python3 check.py`. It prints the score as its last line.", prompt)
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
        worker = assigned(context, track)[0]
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

        tree = offline(k=2, depth=1, tokens=400)
        undeclared = replace(routes(), statement=None)
        with self.assertRaisesRegex(ValueError, "statement"):
            start("undeclared", tree, undeclared)
        self.assertEqual(calls, [])
        self.assertFalse((self.root / "undeclared").exists())
        # A run without orchestrators has no role that needs the declaration.
        self.assertEqual(start("solo", offline("solo", tokens=300), undeclared)["stop"], "tokens")
        # An empty list is a declaration: the statement stands on its own.
        self.assertEqual(start("empty", tree, replace(routes(), statement=[]))["stop"], "tokens")
        root = next(req for req in calls if req.role == "root")
        self.assertNotIn("CONTENT OF", root.prompt)
        for statement in (["missing.md"], ["map.csv", "map.csv"], "map.csv", [1]):
            with self.assertRaisesRegex(ValueError, "statement"):
                replace(routes(), statement=statement)


if __name__ == "__main__":
    unittest.main()
