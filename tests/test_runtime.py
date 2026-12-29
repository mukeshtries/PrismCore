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
from tests import EXAMPLES, FIXTURES
from tests.test_search import decisions

COSTS = json.loads((FIXTURES / "costs.json").read_text())


def proposal(code, change="update"):
    return dict(artifact=code, summary="trial", edit=None, change=change)


def reply(body, tokens=100):
    return Reply(body, [dict(input=tokens // 2, output=tokens - tokens // 2)])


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

        def script(req, cancel):
            requests.append(req)
            if req.role == "worker":
                return reply(proposal(req.view["artifacts"]["a0"]))
            return reply(Scripted.split(req.view))

        cfg = Config(k=2, depth=3, levels={3: [15]}, rounds=2, schedule="off")
        report = self.run_case(cfg, script, task, scorer=Private(task))
        self.assertEqual(report["calls"], {"root": 1, "group": 6, "worker": 16, "receiver": 0})
        splits = [r for r in requests if r.role != "worker"]
        self.assertEqual(set(splits[0].view), {"K", "task"})
        for req in splits:
            self.assertNotIn("73", req.prompt)
            self.assertNotIn("PRIVATE_SCORE", req.prompt)
            self.assertNotIn("87", req.prompt)
            self.assertNotIn("AGENTS", req.prompt)
        for actor in {r.actor for r in requests if r.role == "worker"}:
            rows = [r for r in requests if r.actor == actor and r.role == "worker"]
            self.assertEqual(rows[0].view["direction"], rows[1].view["direction"])
            self.assertIn("PRIVATE_SCORE", rows[0].prompt)
            self.assertNotIn("87", rows[0].prompt)
        self.assertEqual(report["cache_hits"], 16)
        self.assertEqual(report["usage"]["simulated"], 2300)

    def test_hidden_marker_after_ignore(self):
        requests = []

        def script(req, cancel):
            requests.append(req)
            if req.role == "worker":
                return reply(
                    proposal(
                        "[5,5,2]" if req.actor == "1.1" else "[8,8,8]",
                        "SECRET_TRACK" if req.actor == "1.1" else "ordinary",
                    )
                )
            if req.role == "receiver":
                return reply(decisions({x["slot"]: "ignore" for x in req.view["offers"]}))
            return reply(Scripted.split(req.view))

        report = self.run_case(Config.profile("lean", rounds=3, schedule="rounds", levels={1: [1]}), script)
        self.assertEqual(report["calls"]["receiver"], 4)
        for req in requests:
            if req.actor == "1.2":
                self.assertEqual("SECRET_TRACK" in req.prompt, req.role == "receiver")
                if req.role == "worker":
                    self.assertIsNone(req.view["reference"])
        self.assertEqual(report["winner"]["author"], "1.1")

    def test_call_counts(self):
        cases = COSTS["call_counts"]
        for idx, case in enumerate(cases):
            with self.subTest(case=case["case"]):
                cfg = Config.profile("solo") if idx == 4 else Config(rounds=12)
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
        def script(req, cancel):
            if req.role == "worker":
                return reply(proposal("[1,2,3]"), 8800 if req.actor == "1.1" and req.round == 1 else 1)
            if req.role == "receiver":
                return reply(decisions({x["slot"]: "ignore" for x in req.view["offers"]}), 1)
            return reply(Scripted.split(req.view), 100)

        report = self.run_case(Config(rounds=12, reserve=10), script)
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

        def script(req, cancel):
            raw = {k: v for k, v in rows[req.role].items() if k not in ("count", "role")}
            if req.role == "worker":
                body = proposal("[1,2,3]")
            elif req.role == "receiver":
                body = decisions({o["slot"]: "ignore" for o in req.view["offers"]})
            else:
                body = Scripted.split(req.view)
            return Reply(body, [raw])

        cfg = Config(tokens=fixture["token_limit"], rounds=2)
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

            def script(req, cancel):
                if req.role != "worker":
                    return reply(Scripted.split(req.view))
                if req.actor == "1.1":
                    code = "[5,5,2]" if req.round == 1 else "[0,0,0]"
                elif req.actor == "1.2":
                    code = "[1,0,0]" if req.round == 1 else "bad"
                else:
                    return reply(dict(proposal("[5,5,2]"), score=9999))
                return reply(proposal(code))

            task = Task("public", "[0,0,0]", metric, [[5, 5, 2]])
            report = Run(
                self.root / metric,
                Config.profile("lean", rounds=2, schedule="off"),
                task,
                Scripted(script=script),
            ).execute()
            self.assertEqual(report["winner"]["artifact"], "[5,5,2]")
            self.assertEqual(report["winner"]["score"], 0)
            self.assertTrue(any(x["local"] and not x["global"] for x in report["trace"]))
            self.assertEqual(report["failed_attempts"], 5)
            self.assertEqual(report["calls"]["worker"], 8)

    def test_invalid_generation_and_context(self):
        report = self.run_case(Config(), lambda r, c: reply({"directions": []}))
        self.assertEqual(report["stop"], "invalid_direction")
        self.assertIsNone(report["winner"])
        self.assertEqual(report["usage"]["simulated"], 100)
        self.assertEqual(report["instance_evaluations"], 0)
        report = Run(self.root / "small", Config(context_bytes=50), demo()).execute()
        self.assertEqual(report["stop"], "context")
        self.assertGreater(report["context_bytes"], 50)
        self.assertEqual(sum(report["calls"].values()), 0)

    def test_soft_and_hard_stop(self):
        for hard in (False, True):
            barrier = threading.Barrier(4)
            interrupted = threading.Event()

            def script(req, cancel):
                if req.role != "worker":
                    return reply(Scripted.split(req.view), 10)
                barrier.wait(timeout=2)
                if req.actor != "1.1" and cancel.wait(0.1):
                    interrupted.set()
                    return Reply(error="interrupted", turns=[{"input": 10}])
                return reply(proposal("[1,0,0]"), 500)

            cfg = Config.profile("lean", tokens=500, reserve=80, hard=hard)
            report = Run(self.root / str(hard), cfg, demo(), Scripted(script=script)).execute()
            self.assertEqual(report["stop"], "tokens")
            self.assertEqual(report["calls"]["worker"], 4)
            self.assertEqual(interrupted.is_set(), hard)
            self.assertGreater(report["usage"]["overrun"], 0)
            self.assertEqual(report["instance_evaluations"], 4 if hard else 7)

    def test_ownership_and_refused_operations(self):
        def script(req, cancel):
            run.operation(req.actor, "wait", req.actor)
            run.operation(req.actor, "message", req.actor, "private")
            run.operation(req.actor, "stop", "foreign")
            return reply(proposal("[1,2,3]"))

        run = Run(self.root / "case", Config.profile("solo", rounds=1), demo(), Scripted(script=script))
        report = run.execute()
        self.assertEqual(report["refused_operations"], 1)
        self.assertEqual(audit(run.store.path), report)

    def test_assignment_allowance_after_evaluation(self):
        report = self.run_case(Config.profile("solo", rounds=2, assignment_tokens=10))
        self.assertEqual(report["calls"]["worker"], 2)
        self.assertEqual(report["assignment_overruns"], 2)
        self.assertGreater(report["instance_evaluations"], 3)

    def test_import_and_combination(self):
        seen = []

        def script(req, cancel):
            if req.role == "worker":
                seen.append(req)
                return reply(proposal("[5,5,2]" if req.actor == "1.1" else "[0,0,0]"))
            if req.role == "receiver":
                actions = {o["slot"]: "adopt" if o["slot"] == "1.1" else "ignore" for o in req.view["offers"]}
                return reply(decisions(actions))
            return reply(Scripted.split(req.view))

        report = self.run_case(Config.profile("lean", rounds=2, schedule="rounds", levels={1: [1]}), script)
        self.assertEqual(report["instance_evaluations"], 7)
        self.assertEqual(report["calls"]["worker"], 8)
        self.assertEqual(report["adoptions"], 1)
        view = next(r.view for r in seen if r.actor == "1.2" and r.round == 2)
        self.assertEqual(view["parent"]["author"], "1.1")
        self.assertNotEqual(view["direction"], view["parent"]["direction"])

    def test_no_valid_solution(self):
        task = Task("public", "bad", "min", [[0, 0, 0]])
        report = self.run_case(Config.profile("solo"), lambda r, c: reply(proposal("bad")), task)
        self.assertIsNone(report["winner"])
        self.assertEqual(report["failed_attempts"], 3)
        self.assertEqual(report["cache_hits"], 3)
        self.assertFalse((self.root / "case" / "winner.txt").exists())

    def test_assignment_stop_is_local(self):
        barrier = threading.Barrier(4)

        def script(req, cancel):
            if req.role != "worker":
                return reply(Scripted.split(req.view))
            if req.actor == "1.1":
                run.operation(req.actor, "stop", req.actor)
            barrier.wait(2)
            if cancel.is_set():
                return Reply(error="stopped", refused=True)
            return reply(proposal("[1,2,3]"))

        run = Run(self.root / "case", Config.profile("lean", rounds=1), demo(), Scripted(script=script))
        report = run.execute()
        self.assertEqual(report["failed_attempts"], 1)
        self.assertEqual(report["calls"]["worker"], 4)
        self.assertEqual(report, audit(run.store.path))

    def test_completion_order_race(self):
        for first in ("1.1", "2.2"):
            gate = threading.Event()

            def script(req, cancel):
                if req.role != "worker":
                    return reply(Scripted.split(req.view))
                if req.actor != first:
                    gate.wait(2)
                return reply(proposal("[1,2,3]"))

            def release(state):
                if state.trace:
                    gate.set()
                return False

            config = Config.profile("lean", rounds=1, ordered=False)
            run = Run(self.root / first, config, demo(), Scripted(script=script), pause_when=release)
            report = run.execute()
            self.assertEqual(report["trace"][0]["id"], first + ":1")
            self.assertEqual(report["winner"]["id"], "1.1:1")
            self.assertEqual(report["cache_hits"], 3)
            self.assertEqual(report["calls"]["worker"], 4)
            self.assertEqual(report, audit(run.store.path))

    def test_modified_checker_cannot_win(self):
        from prismcore.evaluation.external import External

        file = self.root / "checker.py"
        file.write_text((EXAMPLES / "squared.py").read_text())
        scorer = External(file)

        def script(req, cancel):
            file.write_text("# replaced")
            return reply(proposal("[0,0]"))

        task = Task("public", "[0,0]", "min", [[1, 2]])
        result = self.run_case(Config.profile("solo", rounds=1), script, task, scorer=scorer)
        self.assertEqual(result["stop"], "isolation")
        self.assertIsNone(result["winner"])
        self.assertFalse((self.root / "case" / "winner.txt").exists())
        with self.assertRaisesRegex(ValueError, "isolation"):
            audit(self.root / "case")

    def test_wall_and_evaluation_limits(self):
        cfg = Config.profile("solo", wall=1, rounds=3)
        result = self.run_case(cfg)
        self.assertEqual(result["stop"], "wall")
        self.assertEqual(result["calls"]["worker"], 1)
        run = Run(self.root / "eval", Config.profile("solo", evaluations=3), demo())
        result = run.execute()
        self.assertEqual(result["stop"], "evaluations")
        self.assertEqual(result["instance_evaluations"], 3)
        self.assertEqual(result["calls"]["worker"], 1)
        self.assertEqual(result, audit(run.store.path))

    def test_bad_receiver_ignores_entire_batch(self):
        def script(req, cancel):
            if req.role == "worker":
                return reply(proposal("[5,5,2]" if req.actor == "1.1" else "[0,0,0]"))
            if req.role == "receiver":
                return reply(decisions({req.view["offers"][0]["slot"]: "adopt"}))
            return reply(Scripted.split(req.view))

        cfg = Config.profile("lean", schedule="rounds", levels={1: [1], 2: [1]}, rounds=2)
        result = self.run_case(cfg, script)
        self.assertEqual(result["adoptions"], 0)
        self.assertTrue(all(x["status"] == "protocol_error" for x in result["decisions"]))
        self.assertEqual(result["calls"]["receiver"], 4)
        self.assertEqual(result["usage"]["simulated"], 1500)

    def test_context_snapshot_immutable(self):
        def script(req, cancel):
            req.view["direction"]["instruction"] = "tampered"
            return reply(proposal("[1,2,3]"))

        result = self.run_case(Config.profile("solo", rounds=2), script)
        self.assertEqual(result["winner"]["direction"]["instruction"], demo().public)
        self.assertEqual(result, audit(self.root / "case"))

    def test_estimates_trigger_migration_and_account_for_subsets(self):
        def script(req, cancel):
            if req.role == "worker":
                return Reply(proposal("[1,2,3]"), [{"input": 90}])
            if req.role == "receiver":
                return reply(decisions({o["slot"]: "ignore" for o in req.view["offers"]}), 10)
            raw = {"input": 80, "output": 20, "cached_input_subset": 30, "reasoning_subset": 12}
            return Reply(Scripted.split(req.view), [raw])

        cfg = Config.profile("lean", tokens=10000, rounds=2, max_response=100, reserve=100)
        report = self.run_case(cfg, script)
        self.assertEqual(report["calls"]["receiver"], 4)
        self.assertEqual(report["usage"]["estimated"], 8 * 190)
        self.assertEqual(report["roles"]["group"]["cached_input_subset"], 60)
        self.assertEqual(report["roles"]["root"]["reasoning_subset"], 12)
        self.assertEqual(report["usage"]["reported"], 0)
        self.assertEqual(report, audit(self.root / "case"))

    def test_lean_compact_edits_and_history(self):
        run = Run(self.root / "case", Config.profile("lean", rounds=5, schedule="off"), demo())
        report = run.execute()
        entries = run.store.read()
        edits = [run.store.get(row["args"]["response"])["body"] for op, row in entries if op == "reply"]
        self.assertTrue(any(item.get("edit") for item in edits))
        views = [
            run.store.get(row["effect"]["view"])
            for op, row in entries
            if op == "start" and row["args"]["role"] == "worker"
        ]
        self.assertEqual(max(len(view["recent"]) for view in views), 2)
        self.assertEqual(report, audit(run.store.path))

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
