import json
import tempfile
import threading
import unittest
from pathlib import Path

from prismcore.config import Config
from prismcore.evaluation.scoring import Scorer
from prismcore.evaluation.task import Task, demo
from prismcore.orchestration.planning import preview
from prismcore.providers.base import Reply
from prismcore.providers.scripted import Scripted
from prismcore.runtime.engine import Run, audit
from prismcore.storage import Store
from tests import EXAMPLES, FIXTURES
from tests.support import attempts, decisions, edit, external, ignore_all, offline, records, reply, workspaces

COSTS = json.loads((FIXTURES / "costs.json").read_text())


def content(request):
    """Everything a call can see: its prompt and every file of its workspace."""
    return request.prompt + "".join(request.files.values())


class Runtime(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def run_case(self, cfg, script=None, task=None, **args):
        run = Run(self.root / "case", cfg, task or demo(), Scripted(cfg.seed, script), **args)
        return run.execute()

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

        cfg = offline(k=2, depth=3, levels={3: [15]}, rounds=2, schedule="off")
        report = self.run_case(cfg, script, task, scorer=Private(task))
        self.assertEqual(report["calls"], {"root": 1, "group": 6, "worker": 16, "receiver": 0})
        splits = [r for r in requests if r.role != "worker"]
        for req in splits:
            # Direction generation is one tool-free call: a prompt, no workspace, nothing to collect.
            self.assertEqual((req.files, req.artifact, req.agent), ({}, None, False))
            self.assertNotIn("73", req.prompt)
            self.assertNotIn("PRIVATE_SCORE", req.prompt)
            self.assertNotIn("87", req.prompt)
            self.assertNotIn("AGENTS", req.prompt)
            self.assertNotIn("Isolation", req.prompt)
        for actor in {r.actor for r in requests if r.role == "worker"}:
            rows = [r for r in requests if r.actor == actor and r.role == "worker"]
            self.assertEqual(rows[0].prompt, rows[1].prompt)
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
        self.assertEqual(report["cache_hits"], 16)
        self.assertEqual(report["usage"]["simulated"], 2300)

    def test_hidden_marker_after_ignore(self):
        requests = []

        def script(req, work, cancel):
            requests.append(req)
            if req.role == "worker":
                if req.actor == "1.1":
                    return edit(req, work, "[5,5,2]", "SECRET_TRACK")
                return edit(req, work, "[8,8,8]", "ordinary")
            if req.role == "receiver":
                return ignore_all(work)

        cfg = offline(k=2, depth=2, rounds=3, schedule="rounds", levels={1: [1]})
        report = self.run_case(cfg, script)
        self.assertEqual(report["calls"]["receiver"], 4)
        for req in requests:
            if req.actor == "1.2":
                self.assertEqual("SECRET_TRACK" in content(req), req.role == "receiver")
                self.assertEqual("[5,5,2]" in content(req), req.role == "receiver")
                if req.role == "worker":
                    self.assertFalse(any(path.startswith("reference/") for path in req.files))
        self.assertEqual(report["winner"]["author"], "1.1")

    def test_call_counts(self):
        cases = COSTS["call_counts"]
        for idx, case in enumerate(cases):
            with self.subTest(case=case["case"]):
                cfg = Config.profile("solo", rounds=3) if idx == 4 else offline(rounds=12)
                counts = preview(cfg)["calls"]
                if idx == 0:
                    actual = {k: v if k in ("root", "group") else 0 for k, v in counts.items()}
                elif idx == 1:
                    actual = dict(root=0, group=0, worker=counts["worker"] // cfg.rounds, receiver=0)
                elif idx == 2:
                    actual = dict(
                        root=0, group=0, worker=0, receiver=9, offer_slots=preview(cfg)["slots"][50]
                    )
                elif idx == 3:
                    actual = dict(
                        root=0,
                        group=0,
                        worker=0,
                        receiver=counts["receiver"],
                        offer_slots=sum(preview(cfg)["slots"].values()),
                    )
                else:
                    actual = counts
                self.assertEqual(actual, {k: v for k, v in case.items() if k != "case"})

        # One charge crosses all thresholds. All receivers have eleven subsequent rounds.
        def script(req, work, cancel):
            if req.role == "worker":
                return edit(req, work, "[1,2,3]", tokens=8800 if req.actor == "1.1" and req.round == 1 else 1)
            if req.role == "receiver":
                return ignore_all(work, 1)

        report = self.run_case(offline(rounds=12, reserve=10), script)
        self.assertEqual(report["calls"]["receiver"], cases[3]["receiver"])
        self.assertEqual(report["offer_slots"], cases[3]["offer_slots"])
        half = [item for item in report["decisions"] if item["time"] == 50]
        self.assertEqual(len(half), cases[2]["receiver"])
        self.assertEqual(sum(len(item["actions"]) for item in half), cases[2]["offer_slots"])
        self.assertEqual({item["track"] for item in half}, set(report["actors"]) - {"root", "1", "2", "3"})
        self.assertEqual(report["calls"]["worker"], 108)
        self.assertEqual(report["stop"], "rounds")
        self.assertEqual(audit(self.root / "case"), report)

    def test_usage_fixture_with_receiver_trigger(self):
        fixture = COSTS["usage_fixture"]
        rows = {x["role"]: x for x in fixture["calls"]}

        def script(req, work, cancel):
            raw = {k: v for k, v in rows[req.role].items() if k not in ("count", "role")}
            if req.role == "worker":
                body = edit(req, work, "[1,2,3]").body
            elif req.role == "receiver":
                body = ignore_all(work).body
            else:
                body = Scripted.split(req.prompt)
            return Reply(body, [raw])

        cfg = offline(tokens=fixture["token_limit"], rounds=2)
        report = self.run_case(
            cfg,
            script,
            pause_when=lambda state: state.calls["receiver"]
            + sum(r.role == "receiver" for r, *_ in state.active.values())
            == 9,
        )
        self.assertEqual(report["milestones"], fixture["expected_milestones_percent"])
        self.assertEqual(report["usage"]["simulated"], fixture["expected_cumulative_after_each_row"][-1])
        self.assertEqual(sum(report["calls"].values()), fixture["expected_total_invocations"])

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
                (work / req.artifact).unlink()
                return reply({"summary": "removed the file", "change": "none"})

            task = Task("public", "[0,0,0]", metric, [[5, 5, 2]], artifact="candidate.json")
            report = Run(
                self.root / metric,
                offline(k=2, depth=2, rounds=2, schedule="off"),
                task,
                Scripted(script=script),
            ).execute()
            self.assertEqual(report["winner"]["artifact"], "[5,5,2]")
            self.assertEqual(report["winner"]["score"], 0)
            self.assertTrue(any(x["local"] and not x["global"] for x in report["trace"]))
            self.assertEqual(report["failed_attempts"], 5)
            self.assertEqual(report["calls"]["worker"], 8)

    def test_invalid_generation(self):
        report = self.run_case(offline(), lambda r, w, c: reply({"directions": []}))
        self.assertEqual(report["stop"], "invalid_direction")
        self.assertIsNone(report["winner"])
        self.assertEqual(report["usage"]["simulated"], 100)
        self.assertEqual(report["instance_evaluations"], 0)

    def test_soft_and_hard_stop(self):
        for hard in (False, True):
            barrier = threading.Barrier(4)
            interrupted = threading.Event()

            def script(req, work, cancel):
                if req.role != "worker":
                    return reply(Scripted.split(req.prompt), 10)
                barrier.wait(timeout=2)
                if req.actor == "1.2":
                    # This worker has already edited its candidate when the limit is reached.
                    (work / req.artifact).write_text("[2,0,0]")
                if req.actor != "1.1" and cancel.wait(0.1):
                    interrupted.set()
                    return Reply(error="interrupted", turns=[{"input": 10}])
                return edit(req, work, "[1,0,0]", tokens=500)

            cfg = offline(k=2, depth=2, tokens=500, reserve=80, hard=hard)
            report = Run(self.root / str(hard), cfg, demo(), Scripted(script=script)).execute()
            self.assertEqual(report["stop"], "tokens")
            self.assertEqual(report["calls"]["worker"], 4)
            self.assertEqual(interrupted.is_set(), hard)
            self.assertGreater(report["usage"]["overrun"], 0)
            # Paid work is never dropped: every readable candidate is scored, also after an interrupt.
            # An interrupted worker that changed nothing costs no evaluation.
            self.assertEqual(report["instance_evaluations"], 10 if hard else 7)
            self.assertEqual(report["failed_attempts"], 2 if hard else 0)
            statuses = {row["id"]: row["status"] for row in report["trace"]}
            self.assertEqual(statuses["1.2:1"], "ok")
            self.assertEqual(statuses["2.1:1"], "provider_error" if hard else "ok")

    def test_ownership_and_refused_operations(self):
        def script(req, work, cancel):
            run.operation(req.actor, "wait", req.actor)
            run.operation(req.actor, "message", req.actor, "private")
            run.operation(req.actor, "stop", "foreign")
            return edit(req, work, "[1,2,3]")

        run = Run(self.root / "case", Config.profile("solo", rounds=1), demo(), Scripted(script=script))
        report = run.execute()
        self.assertEqual(report["refused_operations"], 1)
        self.assertEqual(audit(run.store.path), report)

    def test_assignment_allowance_after_evaluation(self):
        report = self.run_case(Config.profile("solo", rounds=2, assignment_tokens=10))
        self.assertEqual(report["calls"]["worker"], 2)
        self.assertEqual(report["assignment_overruns"], 2)
        self.assertGreater(report["instance_evaluations"], 3)
        # The allowance is off unless it is set.
        unset = Run(self.root / "unset", Config.profile("solo", rounds=2), demo()).execute()
        self.assertEqual(unset["assignment_overruns"], 0)
        self.assertEqual({row["reason"] for row in self.stops(self.root / "unset")}, {"ok"})

    @staticmethod
    def stops(path):
        return [
            row["effect"]["stop"]
            for op, row in Store(path).read()
            if op == "settle" and "stop" in row["effect"]
        ]

    def test_import_and_combination(self):
        seen = []

        def script(req, work, cancel):
            if req.role == "worker":
                seen.append(req)
                return edit(req, work, "[5,5,2]" if req.actor == "1.1" else "[0,0,0]")
            if req.role == "receiver":
                return reply(
                    decisions({slot: "adopt" if slot == "1.1" else "ignore" for slot in records(work)})
                )

        cfg = offline(k=2, depth=2, rounds=2, schedule="rounds", levels={1: [1]})
        report = self.run_case(cfg, script)
        self.assertEqual(report["instance_evaluations"], 7)
        self.assertEqual(report["calls"]["worker"], 8)
        self.assertEqual(report["adoptions"], 1)
        first, second = (r for r in seen if r.actor == "1.2")
        donor = next(r for r in seen if r.actor == "1.1")
        # The track continues from the adopted candidate and keeps its own direction.
        self.assertEqual(second.files["candidate.json"], "[5,5,2]")
        self.assertEqual(second.prompt, first.prompt)
        self.assertNotEqual(second.prompt, donor.prompt)
        self.assertEqual(
            [row["author"] for row in attempts(second.files["context/attempts.jsonl"])], ["1.2", "1.1"]
        )
        self.assertFalse(any(path.startswith("reference/") for path in second.files))

    def test_no_valid_solution(self):
        task = Task("public", "bad", "min", [[0, 0, 0]])
        report = self.run_case(Config.profile("solo", rounds=3), lambda r, w, c: edit(r, w, "bad"), task)
        self.assertIsNone(report["winner"])
        self.assertEqual(report["failed_attempts"], 3)
        self.assertEqual(report["cache_hits"], 3)
        self.assertFalse((self.root / "case" / "winner.txt").exists())

    def test_assignment_stop_is_local(self):
        barrier = threading.Barrier(4)

        def script(req, work, cancel):
            if req.role != "worker":
                return None
            if req.actor == "1.1":
                run.operation(req.actor, "stop", req.actor)
            barrier.wait(2)
            if cancel.is_set():
                return Reply(error="stopped", refused=True)
            return edit(req, work, "[1,2,3]")

        run = Run(self.root / "case", offline(k=2, depth=2, rounds=1), demo(), Scripted(script=script))
        report = run.execute()
        self.assertEqual(report["failed_attempts"], 1)
        self.assertEqual(report["calls"]["worker"], 4)
        self.assertEqual(report, audit(run.store.path))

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

            config = offline(k=2, depth=2, rounds=1, ordered=False)
            run = Run(self.root / first, config, demo(), Scripted(script=script), pause_when=release)
            report = run.execute()
            self.assertEqual(report["trace"][0]["id"], first + ":1")
            self.assertEqual(report["winner"]["id"], "1.1:1")
            self.assertEqual(report["cache_hits"], 3)
            self.assertEqual(report["calls"]["worker"], 4)
            self.assertEqual(report, audit(run.store.path))

    def test_modified_evaluator_cannot_win(self):
        code = (EXAMPLES / "squared.py").read_text()
        task, scorer = external(self.root / "task", code, [[1, 2]], initial="[0,0]", metric="min")
        file = self.root / "task" / "driver.py"

        def script(req, work, cancel):
            file.write_text("# replaced")
            return edit(req, work, "[0,0]")

        result = self.run_case(Config.profile("solo", rounds=1), script, task, scorer=scorer)
        self.assertEqual(result["stop"], "evaluator")
        self.assertTrue(result["evaluator_tampered"])
        self.assertIsNone(result["winner"])
        self.assertFalse((self.root / "case" / "winner.txt").exists())
        with self.assertRaisesRegex(ValueError, "evaluator changed"):
            audit(self.root / "case")

    def test_run_ends_when_its_budget_is_spent(self):
        # No round count: each bound ends the run on its own.
        tokens = self.run_case(Config.profile("solo", tokens=450))
        self.assertEqual((tokens["stop"], tokens["calls"]["worker"]), ("tokens", 5))
        self.assertEqual(tokens, audit(self.root / "case"))
        wall = Run(self.root / "wall", Config.profile("solo", wall=4), demo()).execute()
        self.assertEqual((wall["stop"], wall["calls"]["worker"]), ("wall", 4))
        prices = {"input": 0.01, "cached_input": 0.01, "output": 0.01}
        cost = Run(self.root / "cost", Config.profile("solo", prices=prices, cost=2.5), demo()).execute()
        self.assertEqual((cost["stop"], cost["calls"]["worker"]), ("cost", 3))

    def test_wall_and_evaluation_limits(self):
        cfg = Config.profile("solo", wall=1, rounds=3)
        result = self.run_case(cfg)
        self.assertEqual(result["stop"], "wall")
        self.assertEqual(result["calls"]["worker"], 1)
        run = Run(self.root / "eval", Config.profile("solo", rounds=3, evaluations=3), demo())
        result = run.execute()
        self.assertEqual(result["stop"], "evaluations")
        self.assertEqual(result["instance_evaluations"], 3)
        self.assertEqual(result["calls"]["worker"], 1)
        self.assertEqual(result, audit(run.store.path))

    def test_bad_receiver_ignores_entire_batch(self):
        def script(req, work, cancel):
            if req.role == "worker":
                return edit(req, work, "[5,5,2]" if req.actor == "1.1" else "[0,0,0]")
            if req.role == "receiver":
                return reply(decisions({sorted(records(work))[0]: "adopt"}))

        cfg = offline(k=2, depth=2, schedule="rounds", levels={1: [1], 2: [1]}, rounds=2)
        result = self.run_case(cfg, script)
        self.assertEqual(result["adoptions"], 0)
        self.assertTrue(all(x["status"] == "protocol_error" for x in result["decisions"]))
        # The record says what was wrong with the structure.
        self.assertTrue(
            all("one decision for each of the 2 slots" in x["reason"] for x in result["decisions"])
        )
        self.assertEqual(result["calls"]["receiver"], 4)
        self.assertEqual(result["usage"]["simulated"], 1500)

    def test_request_is_private_to_the_call(self):
        def script(req, work, cancel):
            # A provider cannot alter what the next call or the audit sees.
            req.files[req.artifact] = "tampered"
            req.files["extra.txt"] = "tampered"
            (work / "extra.txt").write_text("left behind")
            return edit(req, work, "[1,2,3]")

        result = self.run_case(Config.profile("solo", rounds=2), script)
        self.assertEqual(result["winner"]["direction"], {})
        second = workspaces(Store(self.root / "case"))[1]
        self.assertEqual(second["files"]["candidate.json"], "[1,2,3]")
        self.assertNotIn("extra.txt", second["files"])
        self.assertIn("None. The task statement is your only instruction.", second["prompt"])
        self.assertEqual(result, audit(self.root / "case"))

    def test_estimates_trigger_migration_and_account_for_subsets(self):
        def script(req, work, cancel):
            if req.role == "worker":
                return Reply(edit(req, work, "[1,2,3]").body, [{"input": 90}])
            if req.role == "receiver":
                return ignore_all(work, 10)
            raw = {"input": 80, "output": 20, "cached_input_subset": 30, "reasoning_subset": 12}
            return Reply(Scripted.split(req.prompt), [raw])

        cfg = offline(k=2, depth=2, tokens=10000, rounds=2, max_response=100, reserve=100)
        report = self.run_case(cfg, script)
        self.assertEqual(report["calls"]["receiver"], 4)
        self.assertEqual(report["usage"]["estimated"], 8 * 190)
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

        report = self.run_case(Config.profile("solo", rounds=1), scorer=Bad())
        self.assertIsNone(report["winner"])
        self.assertEqual(report["trace"][0]["status"], "invalid_score")
        self.assertEqual(report, audit(self.root / "case"))

    def test_injected_clock(self):
        ticks = iter(range(100))
        report = self.run_case(Config.profile("solo", rounds=10, wall=3), clock=lambda: next(ticks))
        self.assertEqual(report["stop"], "wall")
        self.assertLess(report["calls"]["worker"], 10)
        self.assertEqual(report, audit(self.root / "case"))
