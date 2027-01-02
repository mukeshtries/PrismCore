"""What a run records through PrismTrace, and the stage files, against a run worked out by hand."""

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from prismcore.evaluation.scoring import Result, Scorer
from prismcore.evaluation.task import Task, demo
from prismcore.providers.base import Reply
from prismcore.providers.scripted import Scripted
from prismcore.runtime.engine import METHODS, Run, audit, fork, replay, source
from prismtrace import stages, trace
from prismtrace.cli import main as prismtrace
from prismtrace.storage import Store
from tests.support import decisions, edit, live, offline, reply, rounds
from tests.test_failures import one_round, planned
from tests.test_workspace import Lines, task, uneven

ROOT = Path(__file__).parents[1]
NAMES = set(stages.STAGES)


def load(path):
    return {name: json.loads((path / "prismtrace" / f"{name}.json").read_text()) for name in NAMES}


def versions(path, kind="candidate"):
    """Every recorded version of a kind: its call, its try and its text."""
    rows = [row for op, row in trace.read(path) if op == "version" and row["kind"] == kind]
    return [(row["call"], row["try"], trace.content(path, row["content"])) for row in rows]


class Numbers:
    """Scores the first line. Instance n adds n. The held-out repeats of the winner drift by 0, 1 and 3."""

    identity = "numbers"

    def __init__(self):
        self.drift = iter((0, 1, 3))

    def score(self, artifact, instances):
        value = int(artifact.splitlines()[0])
        if instances == ["held out"]:
            value += next(self.drift)
        rows = [dict(status="ok", score=value + n, feedback="") for n in range(len(instances))]
        return Result("ok", value, rows)


def small(req, work, cancel):
    """Two tracks and four rounds. Track 1 has an idea in rounds 2 and 3, and track 2 is offered both. The
    numbers in Stages.test_by_hand follow from this."""
    if req.role == "receiver":
        return reply(decisions({"1": "ignore" if req.round == 3 else "combine"}), 20)
    if req.role != "worker":
        return None
    turn = req.actor, req.round
    if turn == ("1", 1):
        answer = edit(req, work, "90\na\nb\nc\n")
        answer.events = [
            dict(type="command_execution", command="python check.py", exit_code=1),
            dict(type="file_change", changes=[]),
        ]
        return answer
    if turn == ("2", 1):
        if (work / "notes.md").exists():
            return edit(req, work, "80\na\nb\n")
        (work / "notes.md").write_text("lower the number\n")
        for text in ("99\na\nb\n", "98\na\nb\n"):
            (work / req.artifact).write_text(text)
            time.sleep(0.4)
        return Reply(error="dropped", fault="transient", refused=True, duration=0.01)
    if turn == ("2", 2):
        turns = [
            dict(input=40, output=20, reasoning_subset=15, model_call=True),
            dict(input=30, output=10, reasoning_subset=5, model_call=True),
        ]
        return Reply(dict(summary="no edit", change=""), turns)
    if turn == ("1", 4):
        return Reply(error="invalid request", fault="request", refused=True, duration=0.01)
    texts = {("1", 2): "88\na\nb\nc\n", ("1", 3): "87\na\nb\nc\n", ("2", 3): "85\na\nb\nc\n"}
    return edit(req, work, texts.get(turn, "70\na\nb\n"))


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / "run"

    def rows(self, name, *fields, records="records"):
        return [tuple(row[field] for field in fields) for row in self.files[name][records]]


class Stages(Case):
    def start(self, **settings):
        job = Task("Lower it.", "100\na\nb\n", "min", [0, 1], ["held out"], repeats=3, artifact="n.txt")
        # One call at a time, in turns. The budget is what these rounds cost, so the run ends with them.
        grace = dict(speculative_grace=0, combine_grace=0, stall_rounds=99)
        cfg = offline(k=2, depth=1, tokens=900, parallel=1, explore_weight=100, **grace, **settings)
        with rounds(4):
            report = Run(self.path, cfg, job, Scripted(script=small), scorer=Numbers()).execute()
        self.assertEqual(report, audit(self.path))
        self.files = load(self.path)
        return report

    def test_by_hand(self):
        self.start(explore_fixes=0)
        self.assertEqual({(f["stop"], f["metric"]) for f in self.files.values()}, {("tokens", "min")})
        # The analysis costs 60, the root 100, a round 100 and a decision 20.
        self.assertEqual(
            self.rows("worker_rounds", "id", "call", "try", "tokens", "parent", "reference", "score"),
            [
                ("1:1", "1-3", 1, 260, "initial", None, 90),
                ("2:1", "1-4", 2, 360, "initial", None, 80),
                ("1:2", "1-6", 1, 460, "1:1", None, 88),
                ("2:2", "1-7", 1, 560, "2:1", None, 80),
                ("1:3", "1-8", 1, 660, "1:2", None, 87),
                ("2:3", "1-10", 1, 780, "2:1", None, 85),
                ("1:4", "1-11", 1, 780, "1:3", None, None),
                ("2:4", "1-13", 1, 900, "2:1", "1:3", 70),
            ],
        )
        self.assertEqual({row["kind"] for row in self.files["worker_rounds"]["records"]}, {"explore"})
        self.assertEqual(
            self.rows(
                "worker_rounds",
                *("score_change", "lines_added", "lines_removed", "same_as_parent", "earlier"),
                *("improved_parent", "improved_track", "improved_run", "candidate_versions"),
            ),
            [
                (-10, 2, 1, False, None, True, True, True, 1),
                (-20, 1, 1, False, None, True, True, True, 3),
                (-2, 1, 1, False, None, True, True, False, 1),
                (0, 0, 0, True, "2:1", False, False, False, 0),
                (-1, 1, 1, False, None, True, True, False, 1),
                (5, 2, 1, False, None, False, False, False, 1),
                # Nothing was scored, so nothing is known about the edit.
                (None, None, None, None, None, None, False, False, 0),
                (-10, 1, 1, False, None, True, True, True, 1),
            ],
        )

        self.assertEqual(
            self.rows(
                "directions",
                *("track", "attempts", "improvements", "last_improved_round", "best", "best_score"),
                records="tracks",
            ),
            [("1", 4, 3, 3, "1:3", 87), ("2", 4, 2, 4, "2:4", 70)],
        )
        # One row for each exchange. Both were caused by a weak round of track 2.
        pairs = self.files["directions"]["similarity"]
        self.assertEqual(
            [(pair["milestone"], pair["tokens"], pair["call"]) for pair in pairs],
            [("2:2", 560, "1-7"), ("2:3", 780, "1-10")],
        )
        self.assertEqual(
            [(pair["candidates"], pair["scores"]) for pair in pairs],
            [(["1:2", "2:1"], [88, 80]), (["1:3", "2:1"], [87, 80])],
        )
        # 88 a b c and 80 a b share two of their seven lines, counted from both sides.
        self.assertAlmostEqual(pairs[0]["lines_in_common"], 4 / 7)

        self.assertEqual(
            self.rows("worker_behaviour", "call", "try", "fault", "completed", "command_count", "tokens"),
            [
                ("1-3", 1, None, True, 1, 260),
                ("1-4", 1, "transient", False, 0, 260),
                ("1-4", 2, None, True, 0, 360),
                ("1-6", 1, None, True, 0, 460),
                ("1-7", 1, None, True, 0, 560),
                ("1-8", 1, None, True, 0, 660),
                ("1-10", 1, None, True, 0, 780),
                ("1-11", 1, "request", False, 0, 780),
                ("1-13", 1, None, True, 0, 900),
            ],
        )
        self.assertEqual(
            self.rows("worker_behaviour", "call", "try", "input_tokens", "thinking_tokens"),
            [
                # Only 1-7 reports thinking. The two failed tries report no usage at all.
                ("1-3", 1, 50, None),
                ("1-4", 1, None, None),
                ("1-4", 2, 50, None),
                ("1-6", 1, 50, None),
                ("1-7", 1, 70, 20),
                ("1-8", 1, 50, None),
                ("1-10", 1, 50, None),
                ("1-11", 1, None, None),
                ("1-13", 1, 50, None),
            ],
        )
        first = self.files["worker_behaviour"]["records"][0]
        self.assertEqual(first["commands"], [dict(command="python check.py", exit_code=1)])
        self.assertEqual(first["tool_events"], dict(command_execution=1, file_change=1))

        self.assertEqual(
            self.rows(
                "parent_selection",
                *("track", "round", "parent", "attempts_on_parent", "rounds_since_improvement"),
            ),
            [
                ("1", 1, "initial", 1, 0),
                ("2", 1, "initial", 1, 0),
                ("1", 2, "1:1", 1, 0),
                ("2", 2, "2:1", 1, 0),
                ("1", 3, "1:2", 1, 0),
                ("2", 3, "2:1", 2, 1),
                ("1", 4, "1:3", 1, 0),
                ("2", 4, "2:1", 3, 2),
            ],
        )

        self.assertEqual(
            self.rows(
                "exchanges",
                *("track", "call", "tokens", "action", "own_score", "offer_score"),
                *("next", "next_score", "combine_change_from_own", "combine_change_from_offer"),
            ),
            [
                ("2", "1-9", 680, "ignore", 80, 88, "2:3", 85, None, None),
                ("2", "1-12", 800, "combine", 80, 87, "2:4", 70, -10, -17),
            ],
        )
        self.assertEqual(
            self.rows("exchanges", "slot", "reason", "note", "offered_before"),
            [("1", "fit", None, False), ("1", "fit", "use the other approach", False)],
        )
        self.assertEqual(self.files["exchanges"]["unserved"], [])

        scored = self.files["evaluator"]
        self.assertEqual(scored["noise"], dict(repeats=3, spread=3))
        self.assertEqual(scored["final_scores"], [70, 71, 73])
        self.assertEqual(
            self.rows("evaluator", "instance", "scored", "lowest", "highest", records="instances"),
            [(0, 8, 70, 100), (1, 8, 71, 101)],
        )
        for row in scored["records"]:
            # A cached result was not scored again, so it has no times.
            self.assertEqual(row["cache_hit"], row["evaluation"] == "proposal-1-7")
            self.assertEqual(row["started"] is None, row["cache_hit"])
            if not row["cache_hit"]:
                self.assertGreaterEqual(row["seconds"], 0)

        spent = self.files["budget"]
        self.assertEqual(
            {role: (row["calls"], row["tokens"]) for role, row in spent["roles"].items()},
            dict(recon=(1, 60), root=(1, 100), worker=(9, 700), receiver=(2, 40)),
        )
        self.assertEqual({k: v["tokens"] for k, v in spent["tracks"].items()}, {"1": 300, "2": 440})
        self.assertEqual([row["id"] for row in spent["improvements"]], ["1:1", "2:1", "2:4"])
        self.assertEqual((spent["total"]["tokens"], spent["tokens_since_last_improvement"]), (900, 0))
        self.assertIsNone(spent["total"]["cost"])
        # Only 1-7 tells its model calls apart. Every other try reported a total or nothing.
        self.assertEqual(
            {row["call"]: row["model_calls"] for row in spent["records"] if row["model_calls"]},
            {
                "1-7": [
                    dict(input=40, cached_input=None, output=20, thinking=15),
                    dict(input=30, cached_input=None, output=10, thinking=5),
                ]
            },
        )

    def test_versions(self):
        self.start()
        found = [row for row in versions(self.path) if row[0] == "1-4"]
        # 99 was replaced before the round ended, and 98 by the retry.
        self.assertEqual(
            found, [("1-4", 1, "99\na\nb\n"), ("1-4", 1, "98\na\nb\n"), ("1-4", 2, "80\na\nb\n")]
        )
        self.assertEqual(versions(self.path, "scratch"), [("1-4", 1, "lower the number\n")])
        tries = [row for row in self.files["worker_behaviour"]["records"] if row["call"] == "1-4"]
        self.assertEqual([row["version_counts"]["scratch"] for row in tries], [1, 0])
        self.assertEqual([list(row["final_files"]) for row in tries], [["notes.md"]] * 2)

    def test_the_command_rebuilds_the_same_files(self):
        self.start()
        folder = self.path / "prismtrace"
        before = {path.name: path.read_bytes() for path in folder.iterdir()}
        self.assertEqual(set(before), {f"{name}.json" for name in NAMES})
        for path in folder.iterdir():
            path.unlink()
        with contextlib.redirect_stdout(io.StringIO()):
            prismtrace(["report", str(self.path)])
        self.assertEqual(before, {path.name: path.read_bytes() for path in folder.iterdir()})

    def test_one_final_repeat_gives_no_noise(self):
        Run(self.path, offline(), demo()).execute()
        scored = load(self.path)["evaluator"]
        self.assertEqual(len(scored["final_scores"]), 1)
        self.assertIsNone(scored["noise"])

    def test_agrees_with_the_run_on_a_long_unordered_search(self):
        cfg = offline(tokens=40_000, ordered=False)
        report = Run(self.path, cfg, task(), Scripted(cfg.seed, uneven), scorer=Lines()).execute()
        self.assertTrue(report["redirections"] and report["decisions"])
        self.assertEqual({row["kind"] for row in report["trace"]}, {"explore", "optimize"})
        self.files = load(self.path)
        state = replay(Store(self.path))
        names = (
            "id",
            "kind",
            "parent",
            "reference",
            "score",
            "status",
            "tokens",
            "improved_run",
            "improved_track",
        )
        fields = "id", "kind", "parent", "reference", "score", "status", "tokens", "global", "local"
        self.assertEqual(
            self.rows("worker_rounds", *names), [tuple(row[f] for f in fields) for row in report["trace"]]
        )
        best = {track: (row.best.id, row.best.score) for track, row in state.tracks.items()}
        found = {
            row[0]: row[1:]
            for row in self.rows("directions", *("track", "best", "best_score"), records="tracks")
        }
        self.assertEqual(found, best)
        self.assertEqual(
            {
                track: list(row["direction"].values())
                for track, row in zip(best, self.files["directions"]["tracks"])
            },
            {
                track: [row.direction[name] for name in self.files["directions"]["tracks"][0]["direction"]]
                for track, row in state.tracks.items()
            },
        )
        for role, row in self.files["budget"]["roles"].items():
            for name in ("calls", "tokens", "simulated", "estimated"):
                self.assertEqual(row[name], report["roles"][role][name])
        actions = [
            a["action"] for d in report["decisions"] for a in sorted(d["actions"], key=lambda a: a["slot"])
        ]
        ours = sorted(self.files["exchanges"]["records"], key=lambda r: (r["call"], r["slot"]))
        self.assertEqual(sorted(r["action"] for r in ours), sorted(actions))
        self.assertEqual(len(ours), report["offer_slots"])
        # Each track's best before a decision is the one its receiver was shown.
        shown = {
            r["args"]["call"]: r["effect"]["files"] for op, r in Store(self.path).read() if op == "start"
        }
        for row in ours:
            text = Store(self.path).get(shown[row["call"]]["best/record.json"])
            self.assertEqual(json.loads(text)["id"], row["own"])

    def test_diagnostics_retention_receivers_and_summary(self):
        class DetailedScorer:
            identity = "detailed"

            def score(self, artifact, instances):
                first = artifact.splitlines()[0]
                if first == "CRASH":
                    row = dict(
                        status="crash",
                        score=200,
                        feedback=dict(checks_passed=0, detail="scratchpad overflow at address 1536"),
                    )
                    return Result("crash", 200, [row])
                value = int(first)
                return Result("ok", value, [dict(status="ok", score=value, feedback=dict(cycles=value))])

        def script(req, work, cancel):
            if req.role == "receiver":
                slot = "2" if req.actor == "1" else "1"
                ans = reply(decisions({slot: "combine"}, "merge mechanisms"), 25)
                ans.workspace = str(work)
                if req.actor == "1":
                    ans.events = [dict(type="read", path=f"offers/{slot}/kernel.py", failed=False)]
                else:
                    ans.events = [dict(type="read", path=f"offers/{slot}/record.json", failed=False)]
                return ans
            if req.role != "worker":
                return None
            # Both tracks have an idea in round 2. Round 3 gains nothing, so each one is offered the other's.
            turn = req.actor, req.round - 1
            if req.round == 1:
                return edit(req, work, f"{96 - int(req.actor)}\n")
            if turn == ("1", 1):
                code = "\n".join(
                    [
                        "90",
                        "# comment line that is definitely longer than sixteen chars",
                        "import math_module_extra_long_name",
                        "short_line",
                        "track_one_unique_mechanism_alpha = 1",
                        "track_one_unique_mechanism_beta = 2",
                        "track_one_unique_mechanism_gamma = 3",
                    ]
                )
                ans = edit(req, work, code + "\n")
                ans.events = [
                    dict(
                        type="command_execution",
                        command="python check.py",
                        exit_code=1,
                        output="line1\nAssertionError: wrong output at idx 7",
                    ),
                    dict(type="file_change", changes=[]),
                ]
                return ans
            if turn == ("2", 1):
                code = "\n".join(
                    [
                        "80",
                        "track_two_unique_mechanism_one = 10",
                        "track_two_unique_mechanism_two = 20",
                        "track_two_unique_mechanism_three = 30",
                    ]
                )
                return edit(req, work, code + "\n")
            if turn == ("1", 3):
                # Combine round: each of the two tracks keeps its own family, so the parent is 1:2 (score 90)
                # and the reference is 2:2 (score 80). Keep all 3 ref lines.
                code = "\n".join(
                    [
                        "70",
                        "track_one_unique_mechanism_alpha = 1",
                        "track_two_unique_mechanism_one = 10",
                        "track_two_unique_mechanism_two = 20",
                        "track_two_unique_mechanism_three = 30",
                    ]
                )
                return edit(req, work, code + "\n")
            if turn == ("2", 3):
                # Combine round: keep only 1 ref line -> retained_material should be False.
                code = "\n".join(
                    [
                        "85",
                        "track_two_unique_mechanism_one = 10",
                        "track_one_unique_mechanism_alpha = 1",
                    ]
                )
                return edit(req, work, code + "\n")
            if turn == ("1", 4):
                return edit(req, work, "CRASH\n")
            return edit(req, work, (work / req.artifact).read_text())

        job = Task("Lower it.", "100\nbase_line_kept_in_all_versions = 0\n", "min", [0], artifact="kernel.py")
        cfg = offline(k=2, depth=1, speculative_grace=0, combine_grace=0, stall_rounds=99)
        with rounds(5):
            report = Run(self.path, cfg, job, Scripted(script=script), scorer=DetailedScorer()).execute()
        self.assertEqual(report, audit(self.path))
        self.files = load(self.path)

        # Outcome taxonomy and failure detail from evaluator feedback.
        outcomes = {
            row["id"]: (row["outcome"], row["failure_detail"])
            for row in self.files["worker_rounds"]["records"]
        }
        self.assertEqual(outcomes["1:2"], ("improved_run", None))
        self.assertEqual(outcomes["2:2"], ("improved_run", None))
        self.assertEqual(outcomes["1:4"], ("improved_run", None))
        self.assertEqual(outcomes["2:4"], ("regressed", None))
        self.assertEqual(outcomes["1:5"], ("crash", "scratchpad overflow at address 1536"))
        self.assertEqual(outcomes["2:5"], ("no_edit", None))

        # Worker behaviour captures failed command tail and file_edits.
        first = next(row for row in self.files["worker_behaviour"]["records"] if row["round"] == 2)
        self.assertEqual((first["failed_commands"], first["file_edits"]), (1, 1))
        self.assertEqual(first["last_failed_command"]["exit_code"], 1)
        self.assertIn("AssertionError: wrong output at idx 7", first["last_failed_command"]["output_tail"])

        # Combine retention excludes comments, imports and <16-char lines.
        by_track = {row["track"]: row for row in self.files["exchanges"]["records"]}
        self.assertEqual(
            (
                by_track["1"]["combine_reference_only_lines"],
                by_track["1"]["combine_retained_lines"],
                by_track["1"]["combine_retained_material"],
                by_track["1"]["next_improved_run"],
            ),
            (3, 3, True, True),
        )
        self.assertEqual(
            (
                by_track["2"]["combine_reference_only_lines"],
                by_track["2"]["combine_retained_lines"],
                by_track["2"]["combine_retained_material"],
                by_track["2"]["next_improved_run"],
            ),
            (3, 1, False, False),
        )

        # Receiver behaviour distinguishes artifact inspection from record-only skimming.
        receivers = {row["track"]: row for row in self.files["exchanges"]["receivers"]}
        self.assertEqual((receivers["1"]["inspected_code"], receivers["2"]["inspected_code"]), (True, False))

        # Summary API and CLI (text and --json).
        summary = stages.summarize(self.path)
        self.assertEqual(summary["overview"]["initial_score"], 100)
        self.assertEqual(summary["overview"]["best_score"], 70)
        self.assertEqual(summary["exchanges"]["combines"]["total"], 2)
        self.assertEqual(summary["exchanges"]["combines"]["retained_material"], 1)
        self.assertEqual(summary["exchanges"]["receivers"]["inspected_code"], 1)
        self.assertEqual(summary["exchanges"]["receivers"]["inspected_rate"], 0.5)
        self.assertEqual(len(summary["recent_failures"]), 1)
        self.assertEqual(summary["recent_failures"][0]["status"], "crash")

        text_out, json_out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(text_out):
            prismtrace(["summary", str(self.path)])
        with contextlib.redirect_stdout(json_out):
            prismtrace(["summary", str(self.path), "--json"])
        self.assertIn("Score (min): 100 -> 70", text_out.getvalue())
        self.assertIn("scratchpad overflow at address 1536", text_out.getvalue())
        self.assertIn("inspected_code=50%", text_out.getvalue())
        self.assertEqual(json.loads(json_out.getvalue()), summary)


def child(root, mode):
    """The process the kill tests start. It stops for good at the point where it is killed."""
    root = Path(root)

    class Stuck(Scorer):
        identity = "same"

        def score(self, artifact, instances):
            if mode == "scoring" and artifact == "[3,0,0]":
                (root / "ready").touch()
                time.sleep(60)
            return super().score(artifact, instances)

    def script(req, work, cancel):
        if req.role != "worker":
            return None
        for text in ("[1,0,0]", "[2,0,0]"):
            (work / req.artifact).write_text(text)
            time.sleep(0.4)
        (work / req.artifact).write_text("[3,0,0]")
        if mode == "call":
            (root / "ready").touch()
            time.sleep(60)
        return reply(dict(summary="s", change="c"))

    scorer = Stuck(demo())
    scorer.identity = "same"
    Run(root / "run", offline("solo"), demo(), Scripted(script=script), scorer=scorer).execute()


class Kill(Case):
    def kill(self, mode):
        code = f"from tests.test_trace import child; child({str(self.root)!r}, {mode!r})"
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(ROOT / "src"), str(ROOT)]))
        run = subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, env=env, stderr=subprocess.PIPE)
        self.addCleanup(run.stderr.close)
        deadline = time.monotonic() + 20
        while not (self.root / "ready").exists():
            if run.poll() is not None or time.monotonic() > deadline:
                run.kill()
                self.fail(run.stderr.read().decode()[-2000:])
            time.sleep(0.01)
        run.send_signal(signal.SIGKILL)
        run.wait()

    def resume(self):
        def script(req, work, cancel):
            if req.role == "worker":
                return edit(req, work, "[4,0,0]" if req.round == 1 else "[5,0,0]")

        scorer = Scorer(demo())
        scorer.identity = "same"
        with rounds(2):
            report = Run.resume(self.path, provider=Scripted(script=script), scorer=scorer).execute()
        self.assertEqual(report, audit(self.path))
        self.files = load(self.path)
        rows = trace.read(self.path)
        for op in ("begin", "final"):
            keys = [(row["call"], row["try"]) for name, row in rows if name == op]
            self.assertEqual(keys, self.rows("worker_behaviour", "call", "try"))
        self.assertIsNone(trace.scan(self.path / trace.STREAM)[3])

    def test_during_a_call(self):
        self.kill("call")
        self.resume()
        self.assertEqual(
            versions(self.path),
            [("1-2", 1, "[1,0,0]"), ("1-2", 1, "[2,0,0]"), ("1-2", 1, "[3,0,0]"), ("1-2", 2, "[4,0,0]")]
            + [("1-4", 1, "[5,0,0]")],
        )
        self.assertEqual(self.rows("worker_rounds", "id", "try"), [("solo:1", 2), ("solo:2", 1)])
        killed = self.files["worker_behaviour"]["records"][0]
        # The killed process returned no transcript, so its commands are unknown and not zero.
        self.assertEqual((killed["interrupted"], killed["command_count"]), (True, None))

    def test_during_scoring(self):
        self.kill("scoring")
        self.resume()
        # Step 1 was cut off during scoring (infrastructure), so the round continued to fix step 2 ([4,0,0]).
        self.assertEqual(
            [text for _, _, text in versions(self.path)],
            ["[1,0,0]", "[2,0,0]", "[3,0,0]", "[4,0,0]", "[5,0,0]"],
        )
        rows = {row["evaluation"]: row for row in self.files["evaluator"]["records"]}
        self.assertEqual(len(rows), len(self.files["evaluator"]["records"]))
        cut = rows["proposal-1-2"]
        self.assertEqual((cut["status"], cut["ended"], cut["seconds"]), ("infrastructure", None, None))
        self.assertIsNotNone(cut["started"])

    def test_through_the_cli_adapter(self):
        """The same with the Codex adapter and its stub binary."""
        from tests.test_failures import LoginPath

        killed = LoginPath("test_sigkill_and_resume")
        killed.setUp()
        self.addCleanup(killed.doCleanups)
        killed.killed("hang", "work")
        one_round(Run.resume(killed.path, provider=planned(killed.root, "hang", "work")))
        self.assertEqual(versions(killed.path), [("1-2", 1, "[5,0,0]"), ("1-2", 2, "[5,5,2]")])

    def test_pause_and_resume(self):
        started = threading.Event()

        def script(req, work, cancel):
            if req.role != "worker":
                return None
            if req.round == 2 and not started.is_set():
                edit(req, work, "[1,1,1]")
                started.set()
                (self.path / "pause").touch()
                cancel.wait(10)
                return Reply(error="interrupted", turns=[{"input": 10}])
            return edit(req, work, f"[{req.round},0,0]")

        stopped = Run(self.path, offline("solo", grace=0), demo(), Scripted(script=script)).execute()
        self.assertEqual(stopped["stop"], "paused")
        self.files = load(self.path)
        self.assertEqual({row["stop"] for row in self.files.values()}, {"paused"})
        self.assertEqual(
            self.rows("worker_behaviour", "call", "try", "interrupted"), [("1-2", 1, False), ("1-3", 1, True)]
        )
        with rounds(2):
            Run.resume(self.path, provider=Scripted(script=script)).execute()
        self.files = load(self.path)
        self.assertEqual(self.rows("worker_rounds", "id", "try"), [("solo:1", 1), ("solo:2", 2)])
        self.assertEqual(
            versions(self.path), [("1-2", 1, "[1,0,0]"), ("1-3", 1, "[1,1,1]"), ("1-3", 2, "[2,0,0]")]
        )


class Unchanged(Case):
    """Recording and reporting may fail. The run may not notice."""

    def test_a_run_with_broken_tracing_is_the_same_run(self):
        baseline = Run(self.root / "baseline", offline(seed=3), demo()).execute()

        def broken(*_, **__):
            raise RuntimeError("tracing is broken")

        for number, target in enumerate(
            (
                "prismtrace.trace.Trace.__init__",
                "prismtrace.trace.Trace.append",
                "prismtrace.capture.look",
                "prismtrace.capture.Watch.__init__",
                "prismtrace.stages.Log",
            )
        ):
            with self.subTest(target), contextlib.redirect_stderr(io.StringIO()) as said:
                path = self.root / str(number)
                with patch(target, broken):
                    report = Run(path, offline(seed=3), demo()).execute()
                self.assertEqual(report, baseline)
                self.assertEqual(audit(path), baseline)
                self.assertIn("tracing is broken", said.getvalue())

    def test_one_failing_stage_does_not_stop_the_others(self):
        with patch.object(stages, "spread", side_effect=RuntimeError("no")):
            with contextlib.redirect_stderr(io.StringIO()):
                Run(self.path, offline(), demo()).execute()
        written = {path.stem for path in (self.path / "prismtrace").iterdir()}
        self.assertEqual(written, NAMES - {"evaluator"})

    def test_audit_ignores_the_trace(self):
        report = Run(self.path, offline(), demo()).execute()
        (self.path / trace.STREAM).write_text("damaged")
        for path in (self.path / trace.CONTENT).iterdir():
            path.write_text("damaged")
        self.assertEqual(audit(self.path), report)

    def test_fork_copies_the_trace(self):
        with rounds(1):
            Run(self.path, offline(), demo()).execute()
        branch = self.root / "branch"
        fork(self.path, branch, tokens=2000)
        self.assertEqual(trace.read(branch), trace.read(self.path))
        self.assertEqual({row["stop"] for row in load(branch).values()}, {"paused"})
        before = trace.read(self.path)
        report = Run.resume(branch).execute()
        self.assertEqual(report, audit(branch))
        self.files = load(branch)
        self.assertEqual(len(self.files["worker_rounds"]["records"]), len(report["trace"]))
        self.assertEqual(self.files["budget"]["total"]["tokens"], report["usage"]["tokens"])
        self.assertTrue(all(row["versions"] is not None for row in self.files["worker_behaviour"]["records"]))
        self.assertEqual(trace.read(self.path), before)

    def test_the_moved_files_identify_the_method(self):
        for name in ("storage", "serialization"):
            self.assertEqual(METHODS[name], f"prismtrace:{name}.py")
            self.assertEqual(source(METHODS[name]), Path(trace.__file__).with_name(f"{name}.py").read_text())


class LiveAdapter(Case):
    def test_versions_come_from_the_adapter_workspace(self):
        one_round(Run(self.path, live(), demo(), planned(self.root, "drop", "work")))
        self.assertEqual(versions(self.path), [("1-2", 1, "[5,0,0]"), ("1-2", 2, "[5,5,2]")])
        self.files = load(self.path)
        self.assertEqual(self.rows("worker_behaviour", "try", "fault"), [(1, "transient"), (2, None)])


if __name__ == "__main__":
    unittest.main()
