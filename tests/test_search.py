import json
import unittest

from prismcore.config import Config
from prismcore.evaluation.task import Task, demo
from prismcore.orchestration.planning import preview
from prismcore.orchestration.search import Candidate, Track, Tree, decide, select
from prismcore.workers.protocol import directions, schema, text, validate_decisions
from prismcore.workers.worker import Context
from tests import FIXTURES
from tests.support import decisions, offline

DATA = json.loads((FIXTURES / "exchange.json").read_text())
COSTS = json.loads((FIXTURES / "costs.json").read_text())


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
        self.tracks = {
            k: Track(k, dict(representation=k, construction="make", improvement="tune"), candidate(k, v))
            for k, v in DATA["snapshot"].items()
        }
        self.target = self.tracks[DATA["receiver"]]

    def test_a_combination_starts_from_the_stronger_candidate_once(self):
        for slot, start, reference, barred in (
            ("C3", "C3", "A1", ()),
            ("B3", "A1", "B3", ()),
            # A barred offer is never the starting one, however good it is.
            ("C3", "A1", "C3", ("C3",)),
        ):
            with self.subTest(slot=slot, barred=barred):
                self.setUp()
                batch = {name: self.tracks[name].best for name in ("A2", "A3", "B3", "C3")}
                direction = self.target.direction
                actions = dict.fromkeys(batch, "ignore") | {slot: "combine"}
                self.assertEqual(decide(self.target, batch, decisions(actions), "min", barred), "combine")
                # The decision itself changes neither the best nor the history.
                self.assertEqual((self.target.best.id, self.target.history), ("A1", []))
                first, other, note, _ = select(self.target)
                self.assertEqual((first.id, other.id, note), (start, reference, "use the other approach"))
                self.target.record(candidate("new", 101), "min")
                self.assertEqual([c and c.id for c in select(self.target)[:2]], ["new", None])
                self.assertEqual(self.target.direction, direction)

    def test_a_bad_batch_changes_nothing(self):
        batch = {name: self.tracks[name].best for name in ("B2", "C3")}
        for actions in (dict.fromkeys(batch, "combine"), {"B2": "combine"}, dict.fromkeys(batch, "adopt")):
            with self.assertRaises(ValueError):
                decide(self.target, batch, decisions(actions), "min")
            self.assertEqual((self.target.best.id, self.target.history), ("A1", []))
            self.assertIsNone(self.target.pair)

    def test_duplicate_payload_ties_and_missing_slots(self):
        batch = {k: candidate(k, v, "same") for k, v in (("x", 104), ("y", 104))}
        request = Context(demo()).receiver(self.target, batch, "min", {})
        self.assertTrue(request.agent)
        self.assertIsNone(request.artifact)
        self.assertEqual(
            set(request.files),
            {"best/candidate.json", "best/record.json", "context/attempts.jsonl", "context/combined.jsonl"}
            | {f"offers/{slot}/{name}" for slot in batch for name in ("candidate.json", "record.json")},
        )
        self.assertEqual(request.files["offers/x/candidate.json"], request.files["offers/y/candidate.json"])
        self.assertIn("Slots: x, y", request.prompt)
        self.assertIn(demo().public, request.prompt)
        with self.assertRaises(ValueError):
            decide(self.target, batch, decisions({"x": "ignore"}), "min")
        decide(self.target, batch, decisions({"x": "ignore", "y": "combine"}), "min")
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
        for score, expected in (
            (row["combine"], [row["combine"], row["local"]]),
            (0.5, [row["local"], 0.5]),
        ):
            decide(t, {"x": candidate("x", score)}, decisions({"x": "combine"}), row["metric"])
            self.assertEqual([a.score for a in select(t)[:2]], expected)

    def test_the_tree(self):
        tree = Tree(offline(k=2, depth=3))
        self.assertEqual((len(tree.nodes), len(tree.leaves)), (7, 8))
        self.assertEqual(Tree(offline("solo")).leaves, ["solo"])
        self.assertEqual(Tree(offline()).leaves, sorted(f"{a}.{b}" for a in (1, 2, 3) for b in (1, 2, 3)))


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
            ("one decision for each of the 2 slots", decisions({"x": "ignore"})),
            ("unknown slot 'z'", decisions({"x": "ignore", "z": "ignore"})),
            ("slot x has more than one decision", {"decisions": decisions({"x": "ignore"})["decisions"] * 2}),
            ("slot y has no valid action", decisions({"x": "ignore", "y": "adopt"})),
            ("more than one combination", decisions({"x": "combine", "y": "combine"})),
            ("no integration note", decisions({"x": "combine", "y": "ignore"}, " \n")),
            ("one decision for each", None),
        ]:
            with self.assertRaisesRegex(ValueError, reason):
                validate_decisions(rows, batch)
        self.assertEqual(text(" two\n lines\t here "), "two lines here")
        self.assertEqual(text(None), "")
        self.assertEqual(set(schema("worker")["properties"]), {"summary", "change"})

    def test_settings(self):
        # A normal run needs no profile: nine tracks, and the offline run carries its own budget.
        self.assertEqual((offline().tracks(), offline().tokens, offline().ordered), (9, 10_000, True))
        self.assertEqual((offline().worth, offline().stall_rounds, offline().effort), (4, 2, "high"))
        self.assertEqual(offline("solo").tracks(), 1)
        # Tree size is bounded by nothing but the configuration.
        self.assertEqual(offline(k=20, depth=2).tracks(), 400)
        for kwargs in (
            dict(k=0),
            dict(tokens=True),
            dict(tokens=0),
            dict(grace=-1),
            dict(k=1),
            dict(depth=0),
        ):
            with self.subTest(kwargs), self.assertRaises(ValueError):
                offline(**kwargs)
        for name in ("reference", "custom", "adaptive", "fork-flush", "offline", "lean"):
            with self.subTest(name), self.assertRaisesRegex(ValueError, "unknown profile"):
                offline(name)
        # A live run states its budget, its own reservation and its maximum response.
        settings = dict(live=True, model="m")
        for name, value in (
            ("tokens", 100),
            ("reserve", 9),
            ("max_response", 9),
            ("call_failures", 3),
            ("backoff", 1),
            ("outage", 2),
        ):
            with self.subTest(name), self.assertRaisesRegex(ValueError, f"{name} must be set"):
                Config.build(**settings)
            settings[name] = value
        self.assertEqual((Config.build(**settings).grace, Config.build(**settings).tracks()), (0, 9))
        with self.assertRaisesRegex(ValueError, "scripted runs"):
            Config.build(ordered=True, **settings)

    def test_only_the_token_budget_is_a_limit(self):
        gone = "rounds", "wall", "evaluations", "cost", "hard", "max_redirects", "round_steps", "call_timeout"
        gone += "patience", "drafts", "method", "schedule", "levels", "exchange", "directions", "recon"
        self.assertFalse(set(gone) & set(offline().record()))

    def test_the_preview(self):
        startup = COSTS["call_counts"][0]
        plan = preview(offline())
        self.assertEqual(plan["calls"], dict(recon=1, root=startup["root"], group=startup["group"]))
        self.assertEqual((plan["tracks"], plan["tokens"]), (9, 10_000))
        self.assertEqual(preview(offline("solo"))["calls"], dict(recon=1, root=0, group=0))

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
