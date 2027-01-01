"""The paper's comparisons: no directions, two exchange rules, custom trees and Fork-and-Flush."""

import tempfile
import unittest
from pathlib import Path

from prismcore.config import Config
from prismcore.orchestration.fork_flush import EXPLORE, ForkFlush
from prismcore.orchestration.planning import preview
from prismcore.orchestration.search import NOTE, Candidate, Track, decide, rule, select
from prismcore.providers.base import Reply
from prismcore.providers.scripted import Scripted
from prismcore.runtime.engine import Run, audit, fork
from prismtrace.storage import Store
from tests.support import edit, offline, workspaces
from tests.test_trace import load
from tests.test_workspace import Lines, task


def candidate(name, score):
    return Candidate(f"{name}:1", f"{score}\n{name}\n", score, name, {}, "summary", "change", [])


def steps(req, work, cancel):
    """Each track lowers the number by its own step, so the last track always leads."""
    if req.role == "worker":
        value = float((work / req.artifact).read_text().splitlines()[0])
        return edit(req, work, f"{value - int(req.actor.replace('.', ''))}\n{req.actor}:{req.round}\n")
    if req.role == "receiver":
        raise AssertionError("no orchestrator may be called")
    return None


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def run_it(self, cfg, script=steps, name="run"):
        self.path = self.root / name
        report = Run(self.path, cfg, task(), Scripted(script=script), scorer=Lines()).execute()
        self.assertEqual(report, audit(self.path))
        self.files = load(self.path)
        return report


class Rules(Case):
    def track(self):
        return Track("1", {}, candidate("1", 50))

    def test_the_score_rule_adopts_all_and_continues_from_the_best(self):
        for score, start in ((40, "2:1"), (60, "1:1")):
            track, batch = self.track(), {"2": candidate("2", score), "3": candidate("3", 70)}
            response = rule("score", track, batch, "min")
            self.assertEqual({row["action"] for row in response["decisions"]}, {"adopt"})
            decide(track, batch, response, "min")
            self.assertEqual((select(track)[0].id, select(track)[1]), (start, None))
            self.assertEqual(len(track.history), 2)

    def test_the_combine_rule_takes_only_a_better_top_offer(self):
        for metric, scores, expected in (
            ("min", (40, 45), "2"),
            ("min", (45, 40), "3"),
            ("min", (50, 60), None),
            ("max", (60, 55), "2"),
            ("max", (40, 45), None),
        ):
            with self.subTest(metric=metric, scores=scores):
                track = self.track()
                batch = {str(n): candidate(str(n), s) for n, s in enumerate(scores, 2)}
                response = rule("combine", track, batch, metric)
                rows = {row["slot"]: (row["action"], row["note"]) for row in response["decisions"]}
                self.assertEqual(
                    rows, {s: ("combine", NOTE) if s == expected else ("ignore", None) for s in batch}
                )
                decide(track, batch, response, metric)
                self.assertEqual(track.history, [])
                self.assertEqual(select(track)[1] is not None, expected is not None)

    def test_a_run_applies_each_rule_without_a_model_call(self):
        for policy, action in (("score", "adopt"), ("combine", "combine")):
            with self.subTest(policy):
                cfg = offline(k=2, depth=1, rounds=3, schedule="rounds", levels={1: [1]}, exchange=policy)
                self.run_it(cfg, name=policy)
                self.assertEqual(workspaces(Store(self.path), "receiver"), [])
                self.assertEqual(preview(cfg)["calls"]["receiver"], 0)
                rows = self.files["exchanges"]["records"]
                # Track 2 leads, so it adopts a worse candidate but never combines with one.
                self.assertEqual({r["track"]: r["action"] for r in rows if r["track"] == "1"}, {"1": action})
                own = {r["action"] for r in rows if r["track"] == "2"}
                self.assertEqual(own, {"adopt"} if policy == "score" else {"ignore"})
                second = next(r for r in self.files["worker_rounds"]["records"] if r["id"] == "1:2")
                self.assertEqual(second["parent"], "2:1")
                self.assertEqual(second["reference"], None if policy == "score" else "1:1")
                if policy == "combine":
                    call = next(
                        c for c in workspaces(Store(self.path)) if (c["actor"], c["round"]) == ("1", 2)
                    )
                    self.assertIn(NOTE, call["prompt"])


class Switches(Case):
    def test_without_directions_no_upper_call_is_made(self):
        cfg = offline(k=2, depth=2, rounds=2, schedule="off", directions=False)
        self.assertEqual(preview(cfg)["calls"], dict(root=0, group=0, worker=8, receiver=0))
        self.run_it(cfg)
        store = Store(self.path)
        self.assertEqual(workspaces(store, "root") + workspaces(store, "group"), [])
        calls = workspaces(store)
        self.assertEqual(len(calls), 8)
        for call in calls:
            self.assertIn("None. The task statement is your only instruction.", call["prompt"])

    def test_the_custom_profile_opens_live_trees(self):
        bounds = dict(tokens=1000, live=True, model="m", reserve=9, max_response=9)
        bounds |= dict(backoff=1, outage=2, call_failures=3)
        for k in (2, 3, 4):
            self.assertEqual(Config.profile("custom", k=k, depth=2, **bounds).tracks(), k * k)
            if k != 3:
                with self.assertRaisesRegex(ValueError, "custom profile"):
                    Config.profile("reference", k=k, depth=2, **bounds)
        for change in (dict(directions=False), dict(exchange="score")):
            with self.assertRaisesRegex(ValueError, "custom profile"):
                Config.profile("reference", **bounds, **change)
            Config.profile("custom", **bounds, **change)
        for change in (dict(exchange="vote"), dict(method="other"), dict(harness="other")):
            with self.assertRaisesRegex(ValueError, "must be one of"):
                Config.profile("custom", **bounds, **change)

    def test_the_method_is_fixed_and_the_exchange_may_change_on_a_fork(self):
        self.run_it(offline(k=2, depth=1, rounds=3, schedule="rounds", levels={1: [1]}, exchange="score"))
        for change in (dict(directions=False), dict(harness="claude")):
            with self.assertRaises(ValueError):
                fork(self.path, self.root / "bad", **change)
        branch = self.root / "branch"
        fork(self.path, branch, exchange="combine", rounds=5)
        report = Run.resume(branch, provider=Scripted(script=steps), scorer=Lines()).execute()
        self.assertEqual(report, audit(branch))
        rows = load(branch)["exchanges"]["records"]
        self.assertEqual({r["action"] for r in rows if r["round"] <= 3}, {"adopt"})
        self.assertEqual({r["action"] for r in rows if r["round"] > 3}, {"combine", "ignore"})


class ForkAndFlush(Case):
    def config(self, tokens=10_000, **settings):
        return Config.profile("fork-flush", tokens=tokens, ordered=True, **settings)

    def test_the_schedule_by_hand(self):
        clock = ForkFlush(1000, "min")
        tracks = {str(n): Track(str(n), {}, candidate(str(n), 50 - n)) for n in range(1, 5)}
        self.assertTrue(all(clock.runs(t) for t in tracks.values()))
        for t in tracks.values():
            t.spent = 1000 * EXPLORE // 100
        tracks["2"].busy = True
        self.assertEqual(clock.cross(240, tracks), [])
        tracks["2"].busy = False
        (event,) = clock.cross(240, tracks)
        self.assertEqual((event["leader"], event["batches"]), ("4", {}))
        self.assertEqual([t.name for t in tracks.values() if clock.runs(t)], ["4"])
        self.assertEqual(clock.cross(329, tracks), [])
        tracks["4"].best = candidate("4", 10)
        tracks["4"].history = [tracks["4"].best]
        (event,) = clock.cross(330, tracks)
        self.assertEqual((event["time"], event["forked"]), (33, "4"))
        self.assertEqual({t.best.id for t in tracks.values()}, {"4:1"})
        self.assertEqual([t.spent for t in tracks.values()], [0] * 4)
        # The branches own their histories: one track's next attempt is not in another's.
        tracks["1"].history.append("new")
        self.assertEqual(len(tracks["2"].history), 1)
        self.assertTrue(all(clock.runs(t) for t in tracks.values()))

    def test_a_whole_run(self):
        report = self.run_it(self.config())
        self.assertEqual(report["stop"], "tokens")
        store = Store(self.path)
        self.assertEqual(
            {op["role"] for role in ("root", "group", "receiver") for op in workspaces(store, role)}, set()
        )
        rounds = self.files["worker_rounds"]["records"]
        # 6% of 10,000 is six 100-token rounds per branch. Then only the leader, track 4, runs.
        opening = [r["track"] for r in rounds[:24]]
        self.assertEqual({t: opening.count(t) for t in "1234"}, dict.fromkeys("1234", 6))
        self.assertEqual({r["track"] for r in rounds[24:33]}, {"4"})
        parents = {r["track"]: r["parent"] for r in rounds[33:37]}
        self.assertEqual(set(parents), set("1234"))
        self.assertEqual(len(set(parents.values())), 1)
        self.assertTrue(parents["1"].startswith("4:"))
        self.assertEqual({r["track"] for r in rounds[57:66]}, {"4"})
        self.assertEqual({r["track"] for r in rounds[66:70]}, set("1234"))
        self.assertEqual(self.files["exchanges"]["records"], [])
        self.assertEqual(self.files["exchanges"]["unserved"], [])

    def test_it_resumes_after_a_pause(self):
        paused = []

        def script(req, work, cancel):
            if len(paused) < 1 and req.actor == "4" and req.round == 8:
                paused.append(req)
                return Reply(error="limit", fault="limit", refused=True, duration=0.01)
            return steps(req, work, cancel)

        whole = self.run_it(self.config(), name="whole")
        first = self.run_it(self.config(), script, name="paused")
        self.assertEqual(first["stop"], "paused")
        report = Run.resume(self.path, provider=Scripted(script=script), scorer=Lines()).execute()
        self.assertEqual(report, audit(self.path))
        self.assertEqual((report["stop"], report["winner"]["score"]), ("tokens", whole["winner"]["score"]))

    def test_it_needs_a_budget_and_cannot_be_forked(self):
        for settings, reason in (
            (dict(wall=60), "fork-flush needs"),
            (dict(tokens=100, rounds=3), "fork-flush needs"),
            (dict(tokens=100, depth=2), "fork-flush needs"),
            (dict(tokens=100, directions=True), "fork-flush needs"),
        ):
            with self.assertRaisesRegex(ValueError, reason):
                Config.profile("fork-flush", **settings)
        self.run_it(self.config())
        with self.assertRaisesRegex(ValueError, "cannot be forked"):
            fork(self.path, self.root / "branch")


if __name__ == "__main__":
    unittest.main()
