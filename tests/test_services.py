import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from prismcore.evaluation.evaluator import Evaluator, dedicated
from prismcore.evaluation.scoring import Result, Scorer, checked
from prismcore.evaluation.task import Task, demo
from prismcore.runtime.accounting import Budget
from prismtrace.storage import Store
from tests import FIXTURES
from tests.support import offline

COST = json.loads((FIXTURES / "costs.json").read_text())


class Accounting(unittest.TestCase):
    def test_usage_trace(self):
        fixture = COST["usage_fixture"]
        budget = Budget(offline(tokens=fixture["token_limit"]))
        trace = []
        for row in fixture["calls"]:
            raw = {k: v for k, v in row.items() if k not in ("count", "role")}
            for i in range(row["count"]):
                budget.charge(row["role"], [raw], 1)
            trace.append(budget.tokens)
        self.assertEqual(trace, fixture["expected_cumulative_after_each_row"])
        self.assertEqual(budget.calls, fixture["expected_total_invocations"])
        self.assertEqual(budget.simulated, 1480)
        self.assertEqual(budget.reported, 0)

    def test_missing_partial_and_refusal(self):
        b = Budget(offline(reserve=300, max_response=70, min_samples=2))
        self.assertEqual(b.charge("group", [], 2)["tokens"], 300)
        self.assertEqual(b.charge("group", [{"input": 20}], 2)["tokens"], 90)
        self.assertEqual(b.charge("group", [], 2, refused=True)["tokens"], 0)
        for _ in range(2):
            b.charge("root", [{"input": 70, "output": 30}], 2)
        self.assertEqual(b.charge("root", [], 2)["tokens"], 100)
        self.assertEqual(b.charge("root", [], 0.1)["tokens"], 10)
        self.assertEqual(b.estimated, 500)
        self.assertEqual(b.simulated, 200)

    def test_estimated_charge_advances_clock(self):
        b = Budget(offline(max_response=100))
        b.charge("worker", [{"output": 10}], 1)
        self.assertEqual(b.tokens, 110)
        self.assertEqual(b.estimated, 110)
        self.assertEqual(b.reported, 0)

    def test_multi_turn_and_prices(self):
        b = Budget(offline(prices={"input": 0.01, "cached_input": 0.002, "output": 0.02}, cost=1))
        charge = b.charge(
            "worker",
            [
                {"input": 30, "cached_input_subset": 20, "output": 10, "reasoning_subset": 4},
                {"input": 20, "output": 10},
            ],
            1,
            simulated=False,
        )
        self.assertEqual(charge["tokens"], 70)
        self.assertEqual(b.reported, 70)
        self.assertAlmostEqual(b.cost, 0.74)
        self.assertEqual(b.calls, 1)
        self.assertEqual(charge["turns"], 2)
        b.charge("worker", [{"input": 20, "output": 10}], 1)
        self.assertEqual(b.stop, "cost")

    def test_invalid_subsets_are_not_trusted(self):
        b = Budget(offline(max_response=10))
        bad = b.charge("worker", [dict(input=2, output=3, cached_input_subset=6)], 1)
        self.assertEqual(bad["estimated"], 19)
        self.assertEqual(b.simulated, 0)

    def test_concurrent_admission(self):
        b = Budget(offline(tokens=200, reserve=100))
        barrier = threading.Barrier(8)

        def admit(key):
            barrier.wait()
            return b.admit(key)

        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(sum(pool.map(admit, range(8))), 2)
        self.assertEqual(b.reserved, 200)
        self.assertEqual(b.tokens, 0)


class Evaluation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "run", create=True)
        self.task = demo()
        self.scorer = Scorer(self.task)

    def test_cache_and_split_identity(self):
        f = COST["evaluation_cache"]
        task = Task("public", "P", "min", [1, 2, 3], [4])

        class Letters:
            identity = "letters"

            def score(self, artifact, instances):
                return Result("ok", 1, [dict(status="ok", score=1, feedback=artifact) for _ in instances])

        ids = f["submission_content_ids"]
        barrier = threading.Barrier(len(ids))
        with Evaluator(self.store, task, Letters(), 100) as ev:

            def submit(item):
                n, code = item
                barrier.wait()
                return ev.submit(str(n), code).result()

            with ThreadPoolExecutor(len(ids)) as pool:
                results = list(pool.map(submit, enumerate(ids)))
            self.assertEqual(len(results), f["expected_submission_events"])
            self.assertEqual(sum(r["hit"] for r in results), f["expected_cache_hits"])
            self.assertEqual(len(ev.cache), f["expected_unique_candidates"])
            self.assertEqual(ev.used, f["expected_instance_evaluations"])
            self.assertFalse(ev.submit("hold", "P", split="heldout").result()["hit"])
            self.assertFalse(ev.submit("other", "P", instances=[2, 3, 4]).result()["hit"])
        changed = Letters()
        changed.identity = "changed"
        with Evaluator(self.store, task, changed, 100) as ev:
            self.assertFalse(ev.submit("new", "P").result()["hit"])

    def test_atomic_limit_allows_hits(self):
        with Evaluator(self.store, self.task, self.scorer, len(self.task.training)) as ev:
            with ThreadPoolExecutor(4) as pool:
                results = list(pool.map(lambda n: ev.submit(str(n), f"[1,2,{n}]").result(), range(4)))
            self.assertEqual(sum(r["result"]["status"] == "ok" for r in results), 1)
            self.assertEqual(ev.used, len(self.task.training))
            winner = next(r for r in results if r["result"]["status"] == "ok")
            self.assertTrue(ev.submit("repeat", winner["artifact"]).result()["hit"])

    def test_invalid_score_and_private_feedback(self):
        class Invalid:
            identity = "invalid"

            def score(self, artifact, instances):
                return Result("ok", float("nan"), [])

        with Evaluator(self.store, self.task, Invalid(), 100) as ev:
            result = ev.submit("a", "x").result()["result"]
            self.assertIsNone(result["score"])
            self.assertEqual(result["status"], "invalid_score")

    def test_the_task_owns_the_scoring_rule(self):
        def row(status, score):
            return dict(status=status, score=score, feedback=status)

        # One failed instance out of five, scored 0 by the task, still gives the mean.
        rows = [row("ok", 1), row("ok", 1), row("timeout", 0), row("ok", 1), row("ok", 1)]
        mean = checked(Result("ok", 0.8, rows), 5)
        self.assertEqual((mean.status, mean.score), ("ok", 0.8))
        # A task may report a failure with a penalty score.
        penalty = checked(Result("wrong_answer", 295468, [row("wrong_answer", 295468)]), 1)
        self.assertEqual((penalty.status, penalty.score), ("wrong_answer", 295468))
        self.assertIsNone(checked(Result("crash", None, [row("crash", None)]), 1).score)
        for bad in (
            Result("ok", None, [row("ok", 1)]),
            Result("ok", 1, [row("ok", None)]),
            Result("ok", 1, [row("ok", float("nan"))]),
            Result("passed", 1, [row("ok", 1)]),
            Result("ok", 1, [row("tampered", 1)]),
            Result("ok", 1, [row("ok", 1)] * 2),
            Result("ok", 1, [dict(status="ok", score=1)]),
        ):
            self.assertEqual(checked(bad, 1).status, "invalid_score")
        with Evaluator(
            self.store, self.task, type("Mean", (), dict(identity="mean", score=lambda *_: mean))(), 100
        ) as ev:
            self.assertEqual(ev.submit("a", "x", instances=[1, 2, 3, 4, 5]).result()["result"]["score"], 0.8)

    def test_evaluations_have_their_own_concurrency(self):
        running, peak, lock = [], [], threading.Lock()

        class Slow:
            identity = "slow"

            def score(self, artifact, instances):
                with lock:
                    running.append(artifact)
                    peak.append(len(running))
                threading.Event().wait(0.05)
                with lock:
                    running.remove(artifact)
                return Result("ok", 1, [dict(status="ok", score=1, feedback="") for _ in instances])

        for parallel in (1, 3):
            peak.clear()
            with Evaluator(self.store, self.task, Slow(), 1000, parallel) as ev:
                futures = [ev.submit(f"{parallel}-{n}", f"candidate {parallel} {n}") for n in range(6)]
                self.assertTrue(all(f.result()["result"]["status"] == "ok" for f in futures))
            self.assertEqual(max(peak), parallel)

    def test_core_pinning_is_recorded(self):
        import os

        with dedicated(2) as (cores, note):
            if hasattr(os, "sched_setaffinity") and len(os.sched_getaffinity(0)) > 2:
                self.assertEqual((len(cores), note), (2, "dedicated cores"))
                self.assertFalse(set(cores) & os.sched_getaffinity(0))
            else:
                self.assertIsNone(cores)
                self.assertIn("not pinned", note)

    def test_data_only(self):
        path = self.store.path / "forbidden"
        code = f"__import__('pathlib').Path({str(path)!r}).touch()"
        for payload in (code, "[1,2,True]", "[1,2,NaN]", "[1,2]", "[1,2,1000]"):
            result = self.scorer.score(payload, self.task.training)
            self.assertEqual(result.status, "wrong_answer")
            self.assertIsNone(result.score)
        self.assertFalse(path.exists())
        score = self.scorer.score(self.task.initial, self.task.training)
        self.assertEqual(len(score.feedback), len(self.task.training))
        self.assertGreater(score.score, 0)

    def test_unfinished_journal_reconciliation(self):
        with Evaluator(self.store, self.task, self.scorer, 100) as ev:
            got = ev.submit("one", self.task.initial).result()
        with Evaluator(self.store, self.task, self.scorer, 100) as ev:
            self.assertEqual(got, ev.submit("one", self.task.initial).result())
            self.assertEqual(ev.used, len(self.task.training))
            with self.assertRaises(ValueError):
                ev.submit("one", "[0,0,1]")

    def test_independent_final_repeats(self):
        task = Task("public", "[0]", "min", [[1]], [[2]], repeats=3)
        with Evaluator(self.store, task, Scorer(task), 100) as ev:
            results = [
                ev.submit(f"final-{i}", "[0]", split="heldout", repeat=i).result()
                for i in range(task.repeats)
            ]
            self.assertFalse(any(r["hit"] for r in results))
            self.assertEqual(ev.used, 3)
