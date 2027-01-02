"""The run decides how long a round lasts, scores its versions as they appear and keeps the best one."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from prismcore.cli import pausing
from prismcore.config import LIVE, Config
from prismcore.evaluation.task import demo
from prismcore.providers.base import Reply
from prismcore.providers.scripted import Scripted
from prismcore.runtime import engine
from prismcore.runtime.engine import Run, audit, pause
from prismtrace import stages
from prismtrace.storage import Store
from tests.support import edit
from tests.test_workspace import Lines


class Slow(Lines):
    """Takes its time over one version."""

    def __init__(self, value, seconds):
        self.value, self.seconds, self.seen = value, seconds, threading.Event()

    def score(self, artifact, instances):
        if artifact.startswith(self.value):
            self.seen.set()
            time.sleep(self.seconds)
        return super().score(artifact, instances)


class Drafts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve() / "run"
        self.task = replace(demo(), initial="100\n", artifact="a.txt", score=None)
        look = patch.object(engine, "LOOK", 0.02)
        look.start()
        self.addCleanup(look.stop)

    def config(self, **settings):
        return Config.profile("solo", **(dict(rounds=1, drafts=True) | settings))

    def execute(self, script, scorer=None, **settings):
        run = Run(
            self.path, self.config(**settings), self.task, Scripted(script=script), scorer=scorer or Lines()
        )
        report = run.execute()
        self.assertEqual(report, audit(self.path))
        return report

    def rows(self, kind):
        return [row for op, row in Store(self.path).read() if op == kind]

    def save(self, work, text, count=None):
        """Save a version, and go on once the run has scored this many."""
        (work / "a.txt").write_text(text)
        until = time.monotonic() + 10
        while count and len(self.rows("draft")) < count:
            self.assertLess(time.monotonic(), until, "the version was not scored")
            time.sleep(0.01)

    def test_the_best_version_of_a_round_is_kept(self):
        for last, text in (("70\n", "scored 70.0"), ("broken\n", "failed (wrong_answer)")):
            with self.subTest(last=last):
                self.path = self.path.with_name(last.strip())

                def script(req, work, cancel):
                    self.save(work, "60\n", 1)
                    self.save(work, "80\n", 2)
                    return edit(req, work, last)

                report = self.execute(script)
                winner = report["winner"]
                self.assertEqual((winner["artifact"], winner["score"]), ("60\n", 60))
                self.assertEqual(
                    winner["summary"],
                    f"trial. The last version {text}. An earlier one of this round scored better and was kept.",
                )
                self.assertEqual(report["drafts"], dict(scored=2, kept=1))
                self.assertEqual((len(report["trace"]), report["failed_attempts"]), (1, 0))

    def test_the_last_version_wins_when_it_is_the_best(self):
        def script(req, work, cancel):
            self.save(work, "60\n", 1)
            return edit(req, work, "50\n")

        report = self.execute(script)
        self.assertEqual((report["winner"]["artifact"], report["winner"]["summary"]), ("50\n", "trial"))
        self.assertEqual(report["drafts"], dict(scored=1, kept=0))

    def test_a_last_version_that_was_scored_already_is_not_charged_again(self):
        def script(req, work, cancel):
            self.save(work, "60\n", 1)
            return edit(req, work, "60\n")

        report = self.execute(script)
        # The start, the draft and the final repeats.
        count = len(self.task.training)
        finals = self.task.repeats * len(self.task.heldout or self.task.training)
        self.assertEqual(report["instance_evaluations"], 2 * count + finals)
        self.assertEqual((report["unique_evaluated_proposals"], report["drafts"]["kept"]), (1, 0))

    def test_a_round_that_ends_without_a_usable_file_keeps_its_draft(self):
        def script(req, work, cancel):
            self.save(work, "60\n", 1)
            (work / "a.txt").unlink()
            return Reply(error="stopped after 5 steps", fault="steps", duration=0.01)

        report = self.execute(script)
        self.assertEqual((report["winner"]["artifact"], report["failed_attempts"]), ("60\n", 0))
        self.assertIn("An earlier version of this round was kept.", report["winner"]["summary"])

    def test_a_round_stopped_by_its_time_limit_keeps_the_best_version(self):
        def script(req, work, cancel):
            self.save(work, "60\n", 1)
            self.save(work, "broken\n")
            cancel.wait(10)
            return Reply(error="interrupted", turns=[dict(input=10)])

        report = self.execute(script, call_timeout=1)
        self.assertEqual((report["stop"], report["winner"]["artifact"]), ("rounds", "60\n"))
        self.assertTrue(report["winner"]["summary"].startswith("stopped at call_timeout after 1 seconds. "))

    def test_patience_counts_from_the_last_better_version(self):
        began = []

        def script(req, work, cancel):
            began.append(time.monotonic())
            for n, text in enumerate(("60\n", "50\n", "90\n"), 1):
                cancel.wait(0.3)
                self.save(work, text, n)
            cancel.wait(10)
            began.append(time.monotonic())
            return Reply(error="interrupted", turns=[dict(input=10)])

        report = self.execute(script, patience=0.8)
        self.assertEqual(report["winner"]["artifact"], "50\n")
        self.assertIn("without a better version", report["winner"]["summary"])
        self.assertTrue(1.2 < began[1] - began[0] < 5)

    def test_a_reply_waits_for_the_score_of_an_earlier_version(self):
        scorer = Slow("60", 0.5)

        def script(req, work, cancel):
            self.save(work, "60\n")
            self.assertTrue(scorer.seen.wait(5))
            return edit(req, work, "70\n")

        report = self.execute(script, scorer)
        self.assertEqual(report["winner"]["artifact"], "60\n")
        kinds = [op for op, _ in Store(self.path).read()]
        self.assertLess(kinds.index("draft"), kinds.index("reply"))

    def test_drafts_leave_room_for_the_result_and_the_final_score(self):
        count = len(self.task.training)
        finals = self.task.repeats * len(self.task.heldout or self.task.training)

        def script(req, work, cancel):
            self.save(work, "60\n")
            cancel.wait(0.3)
            return edit(req, work, "70\n")

        report = self.execute(script, evaluations=2 * count + finals)
        self.assertEqual((report["stop"], report["drafts"]["scored"]), ("rounds", 0))
        self.assertEqual(report["winner"]["artifact"], "70\n")

    def test_without_drafts_only_the_last_file_is_scored(self):
        def script(req, work, cancel):
            self.save(work, "60\n")
            cancel.wait(0.3)
            return edit(req, work, "70\n")

        report = self.execute(script, drafts=False)
        self.assertEqual((report["winner"]["artifact"], report["drafts"]["scored"]), ("70\n", 0))

    def test_a_paused_round_keeps_its_drafts(self):
        tries = []

        def script(req, work, cancel):
            tries.append(req.round)
            if len(tries) == 1:
                self.save(work, "60\n", 1)
                pause(self.path)
                cancel.wait(10)
                return Reply(error="interrupted", turns=[dict(input=10)])
            return edit(req, work, "70\n")

        first = self.execute(script, grace=0)
        self.assertEqual((first["stop"], first["trace"]), ("paused", []))
        after = Run.resume(self.path, provider=Scripted(script=script), scorer=Lines()).execute()
        self.assertEqual((after["stop"], after["winner"]["artifact"]), ("rounds", "60\n"))
        self.assertEqual(after, audit(self.path))

    def test_a_crash_while_a_draft_is_scored_loses_nothing(self):
        def script(req, work, cancel):
            self.save(work, "60\n", 1)
            return edit(req, work, "70\n")

        self.execute(script)
        # The evaluator had accepted the draft, but the run had not recorded its score.
        log, ledger = self.path / "events", self.path / "journal"
        rows = log.read_bytes().splitlines(keepends=True)
        cut = next(n for n, row in enumerate(rows) if json.loads(row)["op"] == "draft")
        log.write_bytes(b"".join(rows[:cut]))
        entries = ledger.read_bytes().splitlines(keepends=True)
        known = Store(self.path).read("journal")
        cut = next(n for n, (_, row) in enumerate(known) if row["id"].startswith("draft-"))
        for name, kept in (("accepted", cut + 1), ("scored", cut + 2)):
            with self.subTest(name):
                copy = self.path.with_name(name)
                subprocess.run(["cp", "-R", self.path, copy], check=True)
                (copy / "journal").write_bytes(b"".join(entries[:kept]))

                def finish(req, work, cancel):
                    return edit(req, work, "70\n")

                after = Run.resume(copy, provider=Scripted(script=finish), scorer=Lines()).execute()
                # A check that was cut off is charged once and never repeated.
                self.assertEqual(after["winner"]["artifact"], "60\n" if name == "scored" else "70\n")
                self.assertEqual(after["drafts"]["scored"], 1)
                self.assertEqual(after, audit(copy))

    def test_the_trace_shows_drafts_as_evaluations_and_not_as_attempts(self):
        def script(req, work, cancel):
            self.save(work, "60\n", 1)
            return edit(req, work, "70\n")

        self.execute(script)
        log = stages.Log(self.path)
        names = [row["evaluation"] for row in log.evaluations]
        (draft,) = [name for name in names if name.startswith("draft-")]
        (attempt,) = log.attempts
        self.assertEqual((attempt["evaluation"], attempt["score"]), (draft, 60))
        self.assertEqual(log.raw_text(log.candidates[attempt["id"]]["artifact"]), "60\n")

    def test_settings(self):
        needed = dict(
            model="m", tokens=1000, reserve=10, max_response=5, backoff=1, outage=1, call_failures=3
        )
        cfg = Config.profile("solo", live=True, **needed)
        self.assertEqual({name: getattr(cfg, name) for name in LIVE}, LIVE)
        self.assertIsNone(cfg.patience)
        self.assertFalse(Config.profile("solo", rounds=1).drafts)
        for wrong in (
            dict(round_steps=0),
            dict(round_steps=1.5),
            dict(patience=0),
            dict(patience=5, drafts=False),
            dict(ordered=True),
        ):
            with self.subTest(wrong), self.assertRaises(ValueError):
                self.config(**wrong)


class Interrupt(unittest.TestCase):
    def test_an_interrupt_asks_for_a_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            before = signal.getsignal(signal.SIGINT)
            with pausing(Path(tmp)):
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(0.01)
            self.assertTrue((Path(tmp) / "pause").exists())
            self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_an_interrupted_command_ends_as_a_paused_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "run"
            code = (
                "import sys\n"
                "from prismcore import cli\n"
                "from prismcore.providers.base import Reply\n"
                "from prismcore.providers.scripted import Scripted\n"
                "def script(req, work, cancel):\n"
                "    if req.role == 'worker':\n"
                "        print('working', flush=True)\n"
                "        cancel.wait(30)\n"
                "        return Reply(error='interrupted', turns=[dict(input=10)])\n"
                "cli.backend = lambda config, task: Scripted(script=script)\n"
                "cli.main(['run', sys.argv[1], '--profile', 'solo', '--rounds', '1', '--grace', '0'])\n"
            )
            proc = subprocess.Popen([sys.executable, "-c", code, path], stdout=subprocess.PIPE, text=True)
            self.assertEqual(proc.stdout.readline(), "working\n")
            proc.send_signal(signal.SIGINT)
            out, _ = proc.communicate(timeout=20)
            self.assertEqual((proc.returncode, json.loads(out)["stop"]), (0, "paused"))
            self.assertEqual(audit(path)["stop"], "paused")


if __name__ == "__main__":
    unittest.main()
