import json
import unittest

from prismcore.config import Config
from prismcore.orchestration.search import Candidate, Schedule, Track, Tree, decide, select
from prismcore.workers.protocol import directions, proposal
from prismcore.workers.worker import Context
from tests import FIXTURES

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


def decisions(actions, note="use the other approach"):
    return {
        "decisions": [
            dict(slot=key, action=value, reason="fit", note=note if value == "combine" else None)
            for key, value in actions.items()
        ]
    }


class Exchange(unittest.TestCase):
    def setUp(self):
        self.cfg = Config(tokens=DATA["budget_tokens"])
        self.tree = Tree(self.cfg, list(DATA["snapshot"]))
        self.tracks = {
            k: Track(k, {"representation": k}, candidate(k, v)) for k, v in DATA["snapshot"].items()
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
            start, ref, note = select(self.target)
            self.assertEqual(start.id, expected["start"])
            self.assertEqual(ref and ref.id, expected["reference"])
            if ref:
                self.assertEqual(note, case["note"])
                self.assertEqual(ref.author, "B2")
            self.target.record(candidate("new", expected["new_score"]), "min")
            start, ref, note = select(self.target)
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
        view = Context(self.cfg).receiver(self.target, batch, "min")
        self.assertEqual(len(view["artifacts"]), 2)
        self.assertEqual(len(view["offers"]), 2)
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
            Config(k=2, depth=3)
        cfg = Config(k=2, depth=3, schedule="rounds", levels={1: [1], 2: [2], 3: [1]})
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

    def test_edit_validation(self):
        edit = dict(parent="p", replacements=[dict(old="abc", new="def")])
        result = dict(artifact=None, edit=edit, summary="edited", change="swap")
        self.assertEqual(proposal(result, "p", "abc!"), "def!")
        for parent, text in [("q", "abc!"), ("p", "abc abc"), ("p", "a")]:
            with self.assertRaises(ValueError):
                proposal(result, parent, text)
        for invalid in (
            dict(result, score=0),
            dict(result, artifact="extra"),
            dict(result, summary="bad\nline"),
            dict(result, edit=None),
        ):
            with self.assertRaises(ValueError):
                proposal(invalid, "p", "abc")

    def test_profile_and_limits(self):
        self.assertEqual(Config.profile("lean").history, 2)
        self.assertEqual(Config.profile("solo").depth, 0)
        self.assertEqual(Config.profile("reference").effort, "high")
        for kwargs in (
            {"k": 0},
            {"rounds": -1},
            {"tokens": True},
            {"history": -1},
            {"schedule": "bad"},
            {"levels": {3: [10]}},
            {"wall": 86401},
        ):
            with self.assertRaises(ValueError):
                Config(**kwargs)
