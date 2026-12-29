import json
import unittest

from prismcore.config import Config
from prismcore.evaluation.task import Task, demo
from prismcore.orchestration.planning import preview
from prismcore.orchestration.search import Candidate, Schedule, Track, Tree, decide, select
from prismcore.workers.protocol import directions, schema, text, validate_decisions
from prismcore.workers.worker import Context
from tests import FIXTURES
from tests.support import decisions, offline

DATA = json.loads((FIXTURES / "exchange.json").read_text())


def candidate(label, score, data=None):
    return Candidate(
        label,
        data or f"code-{label}",
        score,
        label,
        {"representation": label, "construction": "make", "improvement": "tune"},
        f"summary {label}",
        f"change {label}",
        [{"status": "ok", "score": score}],
    )


class Exchange(unittest.TestCase):
    def setUp(self):
        self.cfg = offline(tokens=DATA["budget_tokens"])
        self.tree = Tree(self.cfg, list(DATA["snapshot"]))
        self.tracks = {
            k: Track(k, dict(representation=k, construction="make", improvement="tune"), candidate(k, v))
            for k, v in DATA["snapshot"].items()
        }
        self.target = self.tracks[DATA["receiver"]]

    def test_crossings(self):
        for row in DATA["crossings"]:
            clock = Schedule(self.tree)
            clock.cross(row["before"], self.tracks)
            events = clock.cross(row["after"], self.tracks)
            batches = [set(e["batches"][self.target.name]) for e in events]
            self.assertEqual(batches, list(map(set, row["batches"])), row)
            self.assertEqual(clock.cross(row["after"], self.tracks), [])
        self.assertEqual(list(Schedule(self.tree).times), DATA["expected_milestones_percent"])

    def test_half_cases(self):
        for case in DATA["at_half"]:
            self.setUp()
            event = Schedule(self.tree).cross(5000, self.tracks)[-1]
            batch = event["batches"][self.target.name]
            direction = self.target.direction
            expected = case["expected"]
            result = decisions(case["actions"], case.get("note", "transfer the idea"))
            if expected.get("reject_batch"):
                with self.assertRaises(ValueError):
                    decide(self.target, batch, result, "min")
                self.assertEqual(self.target.best.id, "A1")
                self.assertFalse(self.target.history)
                self.assertIsNone(self.target.pair)
                continue
            decide(self.target, batch, result, "min")
            self.assertEqual(self.target.best.id, expected["local_best"])
            start, ref, note, _ = select(self.target)
            self.assertEqual(start.id, expected["start"])
            self.assertEqual(ref and ref.id, expected["reference"])
            if ref:
                self.assertEqual(note, case["note"])
                self.assertEqual(ref.author, "B2")
            self.target.record(candidate("new", expected["new_score"]), "min")
            start, ref, note, _ = select(self.target)
            self.assertEqual(start.id, expected["next_ordinary_start"])
            self.assertIsNone(ref)
            self.assertIsNone(note)
            self.assertEqual(self.target.direction, direction)

    def test_snapshot_and_reexport(self):
        clock = Schedule(self.tree)
        batches = clock.cross(5000, self.tracks)[-1]["batches"]
        decide(
            self.tracks["A2"],
            batches["A2"],
            decisions({"A1": "ignore", "A3": "ignore", "B2": "ignore", "C3": "adopt"}),
            "min",
        )
        self.assertEqual(batches["A1"]["A2"].id, "A2")
        self.assertEqual(batches["A1"]["A2"].score, 111)
        self.assertEqual(clock.cross(6000, self.tracks)[0]["batches"]["A1"]["A2"].author, "C3")

    def test_duplicate_payload_ties_and_missing_slots(self):
        batch = {k: candidate(k, v, "same") for k, v in (("x", 104), ("y", 104))}
        request = Context(demo()).receiver(self.target, batch, "min")
        self.assertTrue(request.agent)
        self.assertIsNone(request.artifact)
        self.assertEqual(
            set(request.files),
            {"best/candidate.json", "best/record.json", "context/attempts.jsonl"}
            | {f"offers/{slot}/{name}" for slot in batch for name in ("candidate.json", "record.json")},
        )
        self.assertEqual(request.files["offers/x/candidate.json"], request.files["offers/y/candidate.json"])
        self.assertIn("Slots: x, y", request.prompt)
        self.assertIn(demo().public, request.prompt)
        with self.assertRaises(ValueError):
            decide(self.target, batch, decisions({"x": "adopt"}), "min")
        self.assertEqual(self.target.history, [])
        decide(self.target, batch, decisions({"x": "adopt", "y": "combine"}), "min")
        self.assertEqual(self.target.best.id, "A1")
        self.assertEqual(select(self.target)[1].id, "y")
        self.target.record(candidate("new", 104), "min")
        self.assertEqual(self.target.best.id, "A1")
        self.assertEqual(
            decide(self.target, {"x": candidate("x", 104, "code-A1")}, decisions({"x": "combine"}), "min"),
            "redundant",
        )
        self.assertIsNone(self.target.pair)

    def test_max_and_lower_reference(self):
        row = DATA["max_case"]
        t = Track("local", {}, candidate("local", row["local"]))
        batch = {k: candidate(k, row[k]) for k in ("adopt", "combine")}
        decide(t, batch, decisions({"adopt": "adopt", "combine": "combine"}), row["metric"])
        self.assertEqual([a.score for a in select(t)[:2]], [row["expected_start"], row["expected_reference"]])

    def test_depth_and_round_schedule(self):
        with self.assertRaises(ValueError):
            offline(k=2, depth=3)
        cfg = offline(k=2, depth=3, schedule="rounds", levels={1: [1], 2: [2], 3: [1]})
        tree = Tree(cfg)
        self.assertEqual((len(tree.nodes), len(tree.leaves)), (7, 8))
        tracks = {k: Track(k, {}, candidate(k, i)) for i, k in enumerate(tree.leaves)}
        clock = Schedule(tree)
        for t in tracks.values():
            t.round = 1
        event = clock.cross(0, tracks)[0]
        self.assertEqual(set(event["batches"][tree.leaves[0]]), {tree.leaves[1], tree.leaves[4]})
        self.assertEqual(clock.cross(0, tracks), [])


class Protocol(unittest.TestCase):
    def test_direction_validation(self):
        a = dict(representation="array", construction="build", improvement="search")
        b = dict(a, representation="map")
        self.assertEqual(directions({"directions": [a, b]}, 2), [a, b])
        for seq in ([a], [a, a], [a, dict(b, score=3)], [a, dict(b, improvement=" ")]):
            with self.assertRaises(ValueError):
                directions({"directions": seq}, 2)

    def test_only_structure_is_checked(self):
        long = "first line\nsecond line " + "x" * 5000
        a = dict(representation=long, construction="build", improvement="search")
        b = dict(a, representation="map")
        self.assertEqual(directions({"directions": [a, b]}, 2), [a, b])
        batch = {"x": candidate("x", 1), "y": candidate("y", 2)}
        actions = validate_decisions(decisions({"x": "combine", "y": "ignore"}, long), batch)
        self.assertEqual(actions["x"]["note"], long)
        for reason, rows in [
            ("one decision for each of the 2 slots", decisions({"x": "adopt"})),
            ("unknown slot 'z'", decisions({"x": "adopt", "z": "ignore"})),
            ("slot x has more than one decision", {"decisions": decisions({"x": "adopt"})["decisions"] * 2}),
            ("slot y has no valid action", decisions({"x": "adopt", "y": "merge"})),
            ("more than one combination", decisions({"x": "combine", "y": "combine"})),
            ("no integration note", decisions({"x": "combine", "y": "ignore"}, " \n")),
            ("one decision for each", None),
        ]:
            with self.assertRaisesRegex(ValueError, reason):
                validate_decisions(rows, batch)
        self.assertEqual(text(" two\n lines\t here "), "two lines here")
        self.assertEqual(text(None), "")
        self.assertEqual(set(schema("worker")["properties"]), {"summary", "change"})

    def test_profiles_and_bounds(self):
        self.assertEqual(Config.profile("solo", rounds=1).depth, 0)
        reference = Config.profile("reference", tokens=1000)
        self.assertEqual(
            (reference.effort, reference.wall, reference.record()["rounds"]), ("high", 86400, None)
        )
        self.assertIsNone(reference.assignment_tokens)
        self.assertIsNone(reference.call_timeout)
        self.assertFalse(reference.ordered)
        # Only the offline demo carries a budget and a round count.
        self.assertEqual((offline().rounds, offline().tokens, offline().ordered), (3, 10_000, True))
        # Tree size is bounded by nothing but the configuration.
        self.assertEqual(offline(k=20, depth=2).tracks(), 400)
        for kwargs in (
            {"k": 0},
            {"rounds": -1},
            {"tokens": True},
            {"schedule": "bad"},
            {"levels": {3: [10]}},
            {"grace": -1},
            {"call_timeout": 0},
        ):
            with self.assertRaises(ValueError):
                offline(**kwargs)
        for name, kwargs, reason in (
            ("lean", {}, "unknown profile"),
            ("reference", {"tokens": 1000, "wall": 86401}, "24 hours"),
            ("solo", {}, "at least one finite bound"),
            ("solo", {"evaluations": 10}, "at least one finite bound"),
            ("reference", {"wall": 60, "schedule": "tokens"}, "token schedule requires a token budget"),
            ("solo", {"tokens": 100, "schedule": "rounds"}, "round schedule requires a finite round count"),
            # A live run states its own reservation and maximum response.
            ("solo", {"tokens": 100, "live": True, "model": "m"}, "reserve must be set"),
            ("solo", {"tokens": 100, "live": True, "model": "m", "reserve": 9}, "max_response must be set"),
            (
                "solo",
                dict(tokens=100, live=True, model="m", reserve=9, max_response=9, backoff=1, outage=2),
                "call_failures must be set",
            ),
            (
                "solo",
                {
                    "tokens": 100,
                    "live": True,
                    "model": "m",
                    "reserve": 9,
                    "max_response": 9,
                    "backoff": 1,
                    "outage": 2,
                    "call_failures": 3,
                    "ordered": True,
                },
                "scripted runs",
            ),
        ):
            with self.assertRaisesRegex(ValueError, reason):
                Config.profile(name, **kwargs)
        live = Config.profile(
            "solo",
            tokens=100,
            live=True,
            model="m",
            reserve=9,
            max_response=9,
            backoff=1,
            outage=2,
            call_failures=3,
        )
        self.assertEqual((live.grace, live.record()["wall"]), (0, None))

    def test_preview_without_a_round_count(self):
        plan = preview(Config.profile("reference", tokens=1000))
        self.assertEqual(plan["calls"], dict(root=1, group=3, worker=None, receiver=99))
        self.assertEqual((plan["rounds"], plan["expected_tokens"]), (None, "unknown"))
        self.assertEqual(plan["budget"], dict(tokens=1000, wall=86400, evaluations=None, cost=None))

    def test_task_owns_the_artifact_limit_and_layout(self):
        self.assertTrue(Task("p", "x" * 200_000, "min", [1]).fits("y" * 10**6))
        self.assertFalse(demo().fits("x" * 65537))
        for fields in (
            dict(artifact="context/a.py"),
            dict(artifact="../a.py"),
            dict(artifact="/a.py"),
            dict(artifact="record.json"),
            dict(support={"offers/readme": "x"}),
            dict(artifact="a.py", support={"a.py": "x"}),
            dict(artifact="a", support={"a/b": "x"}),
            dict(artifact_bytes=0),
        ):
            with self.assertRaises(ValueError):
                Task("p", "x", "min", [1], **fields)
        with self.assertRaisesRegex(ValueError, "artifact size limit"):
            Task("p", "xx", "min", [1], artifact_bytes=1)
