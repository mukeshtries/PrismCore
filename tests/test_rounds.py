"""The two kinds of worker round in whole runs: what each one is given, when a track switches, and how a round
that stopped half-way goes on."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from prismcore.evaluation.task import demo
from prismcore.orchestration.policy import EXPLORE, OPTIMIZE
from prismcore.providers.base import Reply, reopen
from prismcore.providers.scripted import Scripted
from prismcore.runtime.engine import Run, audit, fork, pause
from prismcore.workers.outline import outline
from prismtrace.serialization import parse
from prismtrace.stages import format_summary, summarize, write
from prismtrace.storage import Store
from tests.support import edit, ignore_all, offline, reply, rounds, workspaces
from tests.test_trace import load
from tests.test_workspace import Lines, task

TRACKS = "1.1", "1.2", "2.1", "2.2"


def steps(gains, req, work):
    """The first rounds score 50, 51, 52 and 53. A later one gains nothing unless `gains` names it."""
    if req.role == "receiver":
        return ignore_all(work)
    if req.role != "worker":
        return None
    first = 50 + TRACKS.index(req.actor) if req.actor in TRACKS else 50
    value = float((work / req.artifact).read_text().splitlines()[0])
    value = first if req.round == 1 else value - gains.get(f"{req.actor}:{req.round}", 0)
    return edit(req, work, f"{value:g}\n{req.actor}:{req.round}\n")


def crash(path, kind):
    """Run one track until its first round of this kind has done half of its work, and then die."""

    def script(req, work, cancel):
        if req.kind == kind:
            (work / req.artifact).write_text("49\nhalf\n")
            os._exit(7)
        return steps({}, req, work)

    Run(path, offline("solo", speculative_grace=0), task(), Scripted(script=script), scorer=Lines()).execute()


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve() / "run"

    def execute(self, script, number, profile=None, resume=False, **settings):
        """Run until every track has had this many rounds. A dict is the table of gains for `steps`."""
        play = script if callable(script) else lambda req, work, cancel: steps(script, req, work)
        args = dict(provider=Scripted(script=play), scorer=Lines())
        with rounds(number):
            if resume:
                run = Run.resume(self.path, **args)
            else:
                size = {} if profile else dict(k=2, depth=2)
                settings = size | dict(speculative_grace=0, tokens=1_000_000) | settings
                run = Run(self.path, offline(profile, **settings), task(), **args)
            report = run.execute()
        self.assertEqual(report, audit(self.path))
        return report

    def starts(self, *tracks):
        """What each track did, in order: explore, optimize, redirect or receiver, with its round."""
        found = {}
        for op, row in Store(self.path).read():
            if op == "start" and "." in row["effect"]["actor"]:
                effect = row["effect"]
                what = effect["kind"] or effect["role"]
                found.setdefault(effect["actor"], []).append(f"{what} {effect['round']}")
        return [found[track] for track in tracks]

    def session(self, key):
        """What the agent of a saved session remembers: one line for every try it made."""
        folder = self.path.with_name(f"session-{key[:8]}")
        reopen(type("Saved", (), dict(session=Store(self.path).get(key))), folder)
        return (folder / "memory.txt").read_text().splitlines()

    def kinds(self, report):
        return [row["kind"] for row in report["trace"]]


class Switches(Case):
    def test_the_best_tracks_optimize_and_the_others_redirect(self):
        report = self.execute({"1.1:4": 1, "1.1:5": 1}, 7)
        first, second, *others = self.starts(*TRACKS)
        exploring = ["explore 1", "explore 2", "explore 3"]
        # 1.1 goes on optimizing while that improves its best. Its third optimize round does not.
        self.assertEqual(
            first, exploring + ["optimize 4", "optimize 5", "optimize 6", "redirect 7", "explore 7"]
        )
        self.assertEqual(second[:6], exploring + ["optimize 4", "redirect 5", "explore 5"])
        for track in others:
            self.assertEqual(track[:6], exploring + ["redirect 4", "explore 4", "receiver 5"])
        # A redirect can move a track to another one's version. Its maker's session comes with it.
        taken = [c for c in workspaces(Store(self.path)) if c["kind"] == OPTIMIZE and c["actor"][0] == "2"]
        self.assertTrue(taken)
        for call in taken:
            self.assertEqual(call["parent"][0], "1")
            self.assertEqual(self.session(call["session"])[-1].split()[1], call["parent"])
        self.assertEqual(report["winner"]["id"], "1.1:5")

        write(self.path)
        stages = load(self.path)
        by_hand = {row["id"]: row["kind"] for row in report["trace"]}
        for stage in ("worker_rounds", "parent_selection", "worker_behaviour"):
            rows = stages[stage]["records"]
            self.assertEqual({f"{row['track']}:{row['round']}": row["kind"] for row in rows}, by_hand, stage)
        summary = summarize(self.path)
        self.assertEqual(
            {kind: row["rounds"] for kind, row in summary["kinds"].items()},
            {kind: self.kinds(report).count(kind) for kind in (EXPLORE, OPTIMIZE)},
        )
        self.assertEqual(summary["kinds"][OPTIMIZE]["improved_track"], 2)
        self.assertIn("Rounds: explore=", format_summary(summary))

    def test_a_single_track_goes_back_to_exploring(self):
        report = self.execute({"solo:4": 1}, 8, "solo")
        self.assertEqual(self.kinds(report), [EXPLORE] * 3 + [OPTIMIZE] * 2 + [EXPLORE] * 2 + [OPTIMIZE])
        self.assertEqual(report["calls"]["redirect"], 0)

    def test_an_open_branch_is_finished_first(self):
        report = self.execute({}, 5, "solo", speculative_grace=2, stall_rounds=1)
        rows = {row["id"]: (row["kind"], row["parent"]) for row in report["trace"]}
        # Round 2 rewrote the file without a gain, so it opened a branch of two more rounds.
        self.assertEqual(
            [rows[f"solo:{n}"] for n in range(2, 6)],
            [(EXPLORE, "solo:1"), (EXPLORE, "solo:2"), (EXPLORE, "solo:3"), (OPTIMIZE, "solo:1")],
        )

    def test_offers_wait_until_optimizing_ends(self):
        # 2.2 breaks through while 1.1 is optimizing.
        gains = {f"2.2:{n}": 1 for n in range(2, 6)} | {"2.2:6": 90}
        gains |= {f"1.1:{n}": 1 for n in range(4, 10)}
        report = self.execute(gains, 11)
        progress = {row["id"]: row["progress"] for row in report["trace"]}
        self.assertEqual(progress["2.2:6"], "breakthrough")
        offered = None
        following = []
        for op, row in Store(self.path).read():
            stop = (row.get("effect") or {}).get("stop")
            for event in stop["triggered"] if isinstance(stop, dict) else ():
                if event["time"] == "2.2:6":
                    offered = event["batches"]
            if op == "start" and offered and row["effect"]["actor"] == "1.1":
                following.append(row["effect"]["kind"] or row["effect"]["role"])
        self.assertIn("1.1", offered)
        count = following.index("redirect")
        self.assertGreater(count, 1)
        self.assertEqual(following[:count], [OPTIMIZE] * count)
        self.assertEqual(following[count + 1 : count + 3], ["receiver", EXPLORE])

    def test_one_version_is_optimized_once_at_a_time(self):
        def script(req, work, cancel):
            if req.role == "worker" and req.round == 1:
                # Two tracks find the same version.
                return edit(req, work, "50\nthe same\n" if req.actor[0] == "1" else "90\n")
            if req.role == "worker":
                return reply(dict(summary="nothing", change="none"))
            return steps({}, req, work)

        self.execute(script, 4)
        one, two = self.starts("1.1", "1.2")
        self.assertEqual(one[3], "optimize 4")
        self.assertEqual(two[3:5], ["redirect 4", "explore 4"])

    def test_every_edited_file_is_scored_and_a_broken_round_ends_optimizing(self):
        for edited in (True, False):
            with self.subTest(edited=edited):
                self.path = self.path.with_name(f"edited-{edited}")

                def script(req, work, cancel):
                    if req.kind == OPTIMIZE and req.round == 4:
                        if edited:
                            (work / req.artifact).write_text("42\nbefore the crash\n")
                        return Reply(error="turn failed", fault="request", turns=[dict(input=9)])
                    return steps({}, req, work)

                report = self.execute(script, 5)
                row = next(row for row in report["trace"] if row["id"] == "1.1:4")
                self.assertEqual((row["kind"], row["score"]), (OPTIMIZE, 42 if edited else None))
                following = "optimize 5" if edited else "redirect 5"
                self.assertEqual(self.starts("1.1")[0][4], following)
                if edited:
                    self.assertEqual(report["winner"]["summary"], "turn failed")
                    # The session of the crashed agent was saved too, and the next round goes on with it.
                    call = next(c for c in workspaces(Store(self.path)) if c["round"] == 5)
                    self.assertEqual(self.session(call["session"]), ["explore 1.1:1", "optimize 1.1:4"])


class Sessions(Case):
    def test_an_optimize_round_goes_on_with_a_copy_of_the_best_version_s_session(self):
        seen = {}

        def script(req, work, cancel):
            if req.role == "worker":
                seen[req.round] = (work.parent / "session" / "memory.txt").read_text().splitlines()
            return steps({"solo:2": 1, "solo:5": 1}, req, work)

        report = self.execute(script, 6, "solo")
        # Rounds 3 and 4 came after the best version, so its agent never heard of them.
        self.assertEqual(seen[4], ["explore solo:4"])
        self.assertEqual(seen[5], ["explore solo:2", "optimize solo:5"])
        self.assertEqual(seen[6], ["explore solo:2", "optimize solo:5", "optimize solo:6"])
        calls = {call["round"]: call for call in workspaces(Store(self.path))}
        for number, call in calls.items():
            optimizing = number > 4
            self.assertEqual(call["kind"], OPTIMIZE if optimizing else EXPLORE)
            self.assertEqual(bool(call["session"]), optimizing)
            self.assertIn(
                "in exactly 5 small loops" if optimizing else "Try one idea that could", call["prompt"]
            )
        self.assertEqual((calls[5]["parent"], calls[6]["parent"]), ("solo:2", "solo:5"))
        self.assertEqual(calls[5]["files"]["solution.txt"], "49\nsolo:2\n")
        # The saved session did not change while a copy of it went on.
        self.assertEqual(self.session(calls[5]["session"]), ["explore solo:2"])
        self.assertEqual(report["winner"]["session"], calls[6]["session"])
        # Every version has its session, and the working copies are gone.
        self.assertEqual(list((self.path / "calls").iterdir()), [])

    def test_a_lost_session_stops_the_audit_and_the_round(self):
        self.execute({}, 3, "solo")
        store = Store(self.path)
        (store.blobs / store_session(store)).unlink()
        with self.assertRaises((ValueError, OSError)), rounds(4):
            Run.resume(self.path, provider=Scripted(), scorer=Lines()).execute()

    def test_the_default_plays_of_both_kinds(self):
        report = Run(self.path, offline("solo"), demo()).execute()
        self.assertEqual((report["stop"], report), ("tokens", audit(self.path)))
        self.assertEqual(set(self.kinds(report)), {EXPLORE, OPTIMIZE})
        changes = [
            parse(line)
            for call in workspaces(Store(self.path))
            for line in call["files"]["context/attempts.jsonl"].splitlines()
        ]
        loops = {row["change"].count("coordinate") for row in changes if row["kind"] == OPTIMIZE}
        self.assertEqual(loops, {5})


def store_session(store):
    """The saved session of the first scored version."""
    for op, row in store.read():
        if op == "reply" and (key := store.get(row["args"]["response"])["session"]):
            return key


class HalfWay(Case):
    """A stopped round goes on: in its own workspace, with its own memory, and as the same attempt."""

    ROUND = {EXPLORE: 1, OPTIMIZE: 4}

    def half(self, kind, stop):
        """A script whose first round of this kind does half of its work and then waits to be stopped."""
        tries = []

        def script(req, work, cancel):
            if req.kind != kind or req.round != self.ROUND[kind]:
                return steps({}, req, work)
            file = work / req.artifact
            tries.append(file.read_text())
            if len(tries) == 1:
                file.write_text("49\nhalf\n")
                stop()
                cancel.wait(20)
                return Reply(error="interrupted", turns=[dict(input=10)])
            return edit(req, work, file.read_text().replace("49\nhalf", "48\nwhole"))

        return script, tries

    def check(self, report, kind, tries):
        number = self.ROUND[kind]
        row = report["trace"][number - 1]
        self.assertEqual((row["id"], row["kind"], row["score"]), (f"solo:{number}", kind, 48))
        # The second try found the edits of the first.
        self.assertEqual(tries[-1], "49\nhalf\n")
        made = next(r for r in workspaces(Store(self.path)) if r["round"] == number)
        before = ["explore solo:1"] if kind == OPTIMIZE else []
        after = [f"{kind} solo:{number}"] * 2
        if kind == OPTIMIZE:
            self.assertEqual(self.session(made["session"]), before)
        answers = [
            Store(self.path).get(row["args"]["response"])
            for op, row in Store(self.path).read()
            if op == "reply" and row["args"]["call"] == made["call"]
        ]
        self.assertEqual(self.session(answers[-1]["session"]), before + after)
        self.assertEqual(report, audit(self.path))

    def test_pause_and_resume(self):
        for kind in (EXPLORE, OPTIMIZE):
            with self.subTest(kind):
                self.path = self.path.with_name(kind)
                script, tries = self.half(kind, lambda: pause(self.path))
                number = self.ROUND[kind]
                stopped = self.execute(script, number, "solo", grace=0)
                self.assertEqual((stopped["stop"], len(stopped["trace"])), ("paused", number - 1))
                self.assertEqual([(h["actor"], h["round"]) for h in stopped["held"]], [("solo", number)])
                with self.assertRaisesRegex(ValueError, "unconsumed assignment"):
                    fork(self.path, self.path.with_name(f"{kind}-fork"))
                report = self.execute(script, number, resume=True)
                self.assertEqual(len(tries), 2)
                self.check(report, kind, tries)

    def test_a_lost_connection_is_retried_in_the_same_round(self):
        for kind in (EXPLORE, OPTIMIZE):
            with self.subTest(kind):
                self.path = self.path.with_name(kind)
                script, tries = self.half(kind, lambda: None)

                def dropping(req, work, cancel):
                    cancel.set() if not tries else None
                    done = script(req, work, cancel)
                    if done and done.error:
                        done.error, done.fault = "connection lost", "transient"
                    return done

                report = self.execute(dropping, self.ROUND[kind], "solo")
                self.assertEqual((len(tries), report["held"]), (2, []))
                self.check(report, kind, tries)

    def test_a_run_that_was_killed(self):
        for kind in (EXPLORE, OPTIMIZE):
            with self.subTest(kind):
                self.path = self.path.with_name(kind)
                code = "import sys; from pathlib import Path; from tests.test_rounds import crash\n"
                code += "crash(Path(sys.argv[1]), sys.argv[2])"
                done = subprocess.run([sys.executable, "-c", code, self.path, kind], cwd=ROOT)
                self.assertEqual(done.returncode, 7)
                script, tries = self.half(kind, lambda: None)
                tries.append("the try of the killed run")
                report = self.execute(script, self.ROUND[kind], resume=True)
                self.check(report, kind, tries)


ROOT = Path(__file__).resolve().parents[1]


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


if __name__ == "__main__":
    unittest.main()
