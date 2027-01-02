import json
import tempfile
import threading
import unittest
from pathlib import Path

from prismcore.evaluation.scoring import Scorer
from prismcore.evaluation.task import Task, demo
from prismcore.providers.base import Reply
from prismcore.providers.scripted import Scripted
from prismcore.runtime.engine import Run, audit
from prismtrace.storage import Store
from tests import EXAMPLES, FIXTURES
from tests.support import (
    attempts,
    decisions,
    edit,
    external,
    ignore_all,
    offline,
    own_code,
    records,
    reply,
    rounds,
    workspaces,
)

COSTS = json.loads((FIXTURES / "costs.json").read_text())


def content(request):
    """Everything a call can see: its prompt and every file of its workspace."""
    return request.prompt + "".join(request.files.values())


class Runtime(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def run_case(self, cfg, script=None, task=None, number=10**6, name="case", **args):
        """Run until the budget is spent, or until every track has had this many rounds."""
        with rounds(number):
            return Run(self.root / name, cfg, task or demo(), Scripted(cfg.seed, script), **args).execute()

    def test_split_privacy_and_fixed_directions(self):
        requests = []
        task = Task("public", "[0,0,73]", "min", [[5, 5, 2]], [[87, 87, 87]])

        class Private(Scorer):
            def score(self, artifact, instances):
                result = super().score(artifact, instances)
                result.feedback[0]["feedback"]["marker"] = "PRIVATE_SCORE"
                return result

        def script(req, work, cancel):
            requests.append(req)
            # A worker that leaves the candidate as it found it.
            return reply({"summary": "kept", "change": "none"}) if req.role == "worker" else None

        cfg = offline(k=2, depth=3)
        report = self.run_case(cfg, script, task, number=2, scorer=Private(task))
        # Each non-improving explore round runs 1 build + 3 fixes = 4 steps; 8 tracks x 2 rounds x 4 = 64.
        calls = dict(recon=1, root=1, group=6, worker=64, receiver=0, redirect=0)
        self.assertEqual(report["calls"], calls)
        splits = [r for r in requests if r.role in ("root", "group")]
        for req in splits:
            # Direction generation is one tool-free call: a prompt, no workspace, nothing to collect.
            self.assertEqual((req.files, req.artifact, req.agent), ({}, None, False))
            self.assertNotIn("73", req.prompt)
            self.assertNotIn("PRIVATE_SCORE", req.prompt)
            self.assertNotIn("87", req.prompt)
            self.assertNotIn("AGENTS", req.prompt)
            self.assertNotIn("Isolation", req.prompt)
        for actor in {r.actor for r in requests if r.role == "worker"}:
            rows = [r for r in requests if r.actor == actor and r.role == "worker" and r.step == 1]
            # The second round differs only in what it can read about the first.
            first, second = (row.prompt.split("# Evidence")[0] for row in rows)
            self.assertEqual(first, second)
            self.assertTrue(rows[0].agent)
            self.assertEqual(rows[0].artifact, task.artifact)
            self.assertEqual(rows[0].files[task.artifact], "[0,0,73]")
            self.assertIn("PRIVATE_SCORE", rows[0].files["context/feedback.json"])
            # No artifact or feedback is inlined in the prompt, and held-out data is nowhere.
            self.assertNotIn("73", rows[0].prompt)
            self.assertNotIn("PRIVATE_SCORE", rows[0].prompt)
            self.assertNotIn("87", content(rows[0]))
            self.assertNotIn("AGENTS", content(rows[0]))
            self.assertIn("Work only inside this directory", rows[0].prompt)
        self.assertEqual(report["cache_hits"], 64)
        self.assertEqual(report["usage"]["simulated"], 60 + 7100)

    def test_hidden_marker_after_ignore(self):
        requests = []

        def script(req, work, cancel):
            requests.append(req)
            if req.role == "worker":
                if req.actor == "1.1" and req.round > 1:
                    return edit(req, work, "[5,5,2]", "SECRET_TRACK")
                return edit(req, work, "[5,5,3]" if req.actor == "1.1" else "[8,8,8]", "ordinary")
            if req.role == "receiver":
                return ignore_all(work)

        report = self.run_case(offline(k=2, depth=2, stall_rounds=99), script, number=5)
        # The gain of 1.1 is offered once to each of the others, whose rounds are worth nothing.
        self.assertEqual(report["calls"]["receiver"], 3)
        for req in requests:
            if req.actor == "1.2":
                self.assertEqual("SECRET_TRACK" in content(req), req.role == "receiver")
                self.assertEqual("[5,5,2]" in content(req), req.role == "receiver")
                if req.role == "worker":
                    self.assertFalse(any(path.startswith("reference/") for path in req.files))
        self.assertEqual(report["winner"]["author"], "1.1")

    def test_the_first_round_of_nine_tracks(self):
        ordinary = COSTS["call_counts"][1]
        rows = {row["role"]: row for row in COSTS["usage_fixture"]["calls"]}

        def script(req, work, cancel):
            raw = {k: v for k, v in rows.get(req.role, {}).items() if k not in ("count", "role")}
            if req.role == "worker":
                return Reply(edit(req, work, own_code(req.actor)).body, [raw])
            return Reply(Scripted.split(req.prompt), [raw]) if raw else None

        report = self.run_case(offline(), script, number=1)
        self.assertEqual(report["calls"]["worker"], ordinary["worker"])
        self.assertEqual((report["calls"]["receiver"], report["decisions"]), (0, []))
        for role in ("root", "group", "worker"):
            row = rows[role]
            self.assertEqual(report["calls"][role], row["count"])
            self.assertEqual(report["roles"][role]["tokens"], row["count"] * (row["input"] + row["output"]))

    def test_min_max_and_failed_attempts(self):
        for metric in ("min", "max"):

            def script(req, work, cancel):
                if req.role != "worker":
                    return None
                if req.actor == "1.1":
                    # The runtime owns the score. A number written by the model is not read.
                    done = edit(req, work, "[5,5,2]" if req.round == 1 else "[0,0,0]")
                    done.body["score"] = 9999
                    return done
                if req.actor == "1.2":
                    return edit(req, work, "[1,0,0]" if req.round == 1 else "bad")
                (work / req.artifact).unlink(missing_ok=True)
                return reply({"summary": "removed the file", "change": "none"})

            task = Task("public", "[0,0,0]", metric, [[5, 5, 2]], artifact="candidate.json")
            report = self.run_case(offline(k=2, depth=2), script, task, number=2, name=metric)
            self.assertEqual(report["winner"]["artifact"], "[5,5,2]")
            self.assertEqual(report["winner"]["score"], 0)
            self.assertTrue(any(x["local"] and not x["global"] for x in report["trace"]))
            self.assertEqual(report["failed_attempts"], 5)
            # 1.1: 1+4=5, 1.2: 1+4=5, 2.1: 4+4=8, 2.2: 4+4=8.
            self.assertEqual(report["calls"]["worker"], 26)

    def test_invalid_generation(self):
        report = self.run_case(offline(), lambda r, w, c: None if r.agent else reply({"directions": []}))
        self.assertEqual(report["stop"], "invalid_direction")
        self.assertIsNone(report["winner"])
        self.assertEqual(report["usage"]["simulated"], 60 + 100)
        self.assertEqual(report["instance_evaluations"], 0)

    def test_rounds_in_flight_finish_when_the_budget_is_spent(self):
        barrier, interrupted = threading.Barrier(4), threading.Event()

        def script(req, work, cancel):
            if not req.agent:
                return reply(Scripted.split(req.prompt), 10)
            if req.role == "worker":
                barrier.wait(timeout=5)
                if req.actor != "1.1" and cancel.wait(0.1):
                    interrupted.set()
                return edit(req, work, own_code(req.actor), tokens=500)

        report = self.run_case(offline(k=2, depth=2, tokens=500, reserve=80), script)
        self.assertEqual((report["stop"], report["calls"]["worker"]), ("tokens", 4))
        self.assertFalse(interrupted.is_set())
        self.assertGreater(report["usage"]["overrun"], 0)
        # Paid work is never dropped: every candidate is scored.
        self.assertEqual([row["status"] for row in report["trace"]], ["ok"] * 4)
        self.assertIsNotNone(report["final_score"])
        self.assertEqual(report, audit(self.root / "case"))

    def test_import_and_combination(self):
        seen = []

        def script(req, work, cancel):
            if req.role == "worker":
                seen.append(req)
                if req.actor == "1.1":
                    return edit(req, work, "[5,5,3]" if req.round == 1 else "[5,5,2]")
                return edit(req, work, "[0,0,1]")
            if req.role == "receiver":
                return reply(decisions(dict.fromkeys(records(work), "combine")))

        cfg = offline(k=2, depth=2, stall_rounds=99)
        report = self.run_case(cfg, script, number=3)
        # 1.1 improves in rounds 1 & 2 (1 step each) and repeats in round 3 (4 steps) = 6;
        # the other 3 tracks improve in round 1 (1 step) and repeat in rounds 2 & 3 (4 steps each) = 9 each.
        self.assertEqual(report["calls"]["worker"], 33)
        self.assertEqual(report["calls"]["receiver"], 3)
        first, *_, combined = (r for r in seen if r.actor == "1.2" and r.step == 1)
        donor = next(r for r in seen if r.actor == "1.1")
        # The track continues from the stronger candidate and keeps its own direction.
        self.assertEqual(combined.files["candidate.json"], "[5,5,2]")
        self.assertEqual(combined.files["reference/candidate.json"], "[0,0,1]")
        direction = first.prompt.split("# Direction")[1].split("# The idea")[0]
        self.assertIn(direction, combined.prompt)
        self.assertNotIn(direction, donor.prompt)
        rows = attempts(combined.files["context/attempts.jsonl"])
        self.assertEqual([row["id"] for row in rows], ["1.2:1", "1.2:2"])

    def test_no_valid_solution(self):
        task = Task("public", "bad", "min", [[0, 0, 0]])
        report = self.run_case(
            offline("solo"),
            lambda r, w, c: edit(r, w, "bad") if r.role == "worker" else None,
            task,
            number=3,
        )
        self.assertIsNone(report["winner"])
        self.assertEqual(report["failed_attempts"], 3)
        # 3 rounds x 4 steps (1 build + 3 fixes) = 12 cache hits after initial.
        self.assertEqual(report["cache_hits"], 12)
        self.assertFalse((self.root / "case" / "winner.txt").exists())

    def test_completion_order_race(self):
        for first in ("1.1", "2.2"):
            gate = threading.Event()

            def script(req, work, cancel):
                if req.role != "worker":
                    return None
                if req.actor != first:
                    gate.wait(2)
                return edit(req, work, "[1,2,3]")

            def release(state):
                if state.trace:
                    gate.set()
                return False

            report = self.run_case(
                offline(k=2, depth=2, ordered=False), script, number=1, name=first, pause_when=release
            )
            self.assertEqual(report["trace"][0]["id"], first + ":1")
            self.assertEqual(report["winner"]["id"], "1.1:1")
            self.assertEqual(report["cache_hits"], 3)
            self.assertEqual(report["calls"]["worker"], 4)
            self.assertEqual(report, audit(self.root / first))

    def test_modified_evaluator_cannot_win(self):
        code = (EXAMPLES / "squared.py").read_text()
        task, scorer = external(self.root / "task", code, [[1, 2]], initial="[0,0]", metric="min")
        file = self.root / "task" / "driver.py"

        def script(req, work, cancel):
            if req.role == "worker":
                file.write_text("# replaced")
                return edit(req, work, "[0,0]")

        result = self.run_case(offline("solo"), script, task, scorer=scorer)
        self.assertEqual(result["stop"], "evaluator")
        self.assertTrue(result["evaluator_tampered"])
        self.assertIsNone(result["winner"])
        self.assertFalse((self.root / "case" / "winner.txt").exists())
        with self.assertRaisesRegex(ValueError, "evaluator changed"):
            audit(self.root / "case")

    def test_only_the_budget_ends_a_run(self):
        prices = {"input": 0.01, "cached_input": 0.01, "output": 0.01}
        report = self.run_case(offline("solo", tokens=450, prices=prices))
        # The analysis took 60 and every round 100.
        self.assertEqual((report["stop"], report["calls"]["worker"]), ("tokens", 4))
        self.assertAlmostEqual(report["usage"]["cost"], 4.6)
        self.assertEqual(report, audit(self.root / "case"))

    def test_bad_receiver_ignores_entire_batch(self):
        def script(req, work, cancel):
            if req.role == "worker":
                better = req.round == 2 and req.actor in ("1.1", "1.2")
                return edit(req, work, f"[4,5,{req.actor[-1]}]" if better else own_code(req.actor))
            if req.role == "receiver":
                return reply(decisions({sorted(records(work))[0]: "combine"}))

        result = self.run_case(offline(k=2, depth=2, stall_rounds=99), script, number=4)
        self.assertFalse(any(row["reference"] for row in result["trace"]))
        self.assertTrue(all(x["status"] == "protocol_error" for x in result["decisions"]))
        # The record says what was wrong with the structure.
        reasons = [row["reason"] for row in result["decisions"] if row["track"][0] == "2"]
        self.assertTrue(reasons)
        self.assertTrue(all("one decision for each of the 2 slots" in reason for reason in reasons))

    def test_request_is_private_to_the_call(self):
        def script(req, work, cancel):
            if req.role != "worker":
                return None
            # A provider cannot alter what the next call or the audit sees.
            req.files[req.artifact] = "tampered"
            req.files["extra.txt"] = "tampered"
            (work / "extra.txt").write_text("left behind")
            return edit(req, work, "[1,2,3]")

        result = self.run_case(offline("solo"), script, number=2)
        self.assertEqual(result["winner"]["direction"], {})
        second = workspaces(Store(self.root / "case"))[1]
        self.assertEqual(second["files"]["candidate.json"], "[1,2,3]")
        self.assertNotIn("extra.txt", second["files"])
        self.assertIn("None. The task statement is your only instruction.", second["prompt"])
        self.assertEqual(result, audit(self.root / "case"))

    def test_estimates_account_for_subsets(self):
        def script(req, work, cancel):
            if req.role == "worker":
                return Reply(edit(req, work, own_code(req.actor)).body, [{"input": 90}])
            if req.agent:
                return None
            raw = {"input": 80, "output": 20, "cached_input_subset": 30, "reasoning_subset": 12}
            return Reply(Scripted.split(req.prompt), [raw])

        cfg = offline(k=2, depth=2, tokens=17000, max_response=100, reserve=100)
        report = self.run_case(cfg, script, number=3)
        # Round 1 beats initial (1 step x 4 tracks = 4); rounds 2 & 3 repeat (4 steps x 8 = 32) -> 36 worker calls.
        self.assertEqual(report["usage"]["estimated"], 36 * 190)
        self.assertEqual(report["roles"]["group"]["cached_input_subset"], 60)
        self.assertEqual(report["roles"]["root"]["reasoning_subset"], 12)
        self.assertEqual(report["usage"]["reported"], 0)
        self.assertEqual(report, audit(self.root / "case"))

    def test_failed_checker_never_confers_score(self):
        from prismcore.evaluation.scoring import Result

        class Bad:
            identity = "nan"

            def score(self, code, instances):
                return Result(
                    "ok", float("inf"), [dict(status="ok", score=0, feedback="bad")] * len(instances)
                )

        report = self.run_case(offline("solo"), number=1, scorer=Bad())
        self.assertIsNone(report["winner"])
        self.assertEqual(report["trace"][0]["status"], "invalid_score")
        self.assertEqual(report, audit(self.root / "case"))

    def test_injected_clock(self):
        ticks = iter(range(100))
        report = self.run_case(offline("solo"), clock=lambda: next(ticks), number=3)
        # The clock is only reported. It ends nothing.
        self.assertGreater(report["usage"]["elapsed"], 3)
        self.assertEqual(len(report["trace"]), 3)
        self.assertEqual(report, audit(self.root / "case"))
