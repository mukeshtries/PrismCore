"""Adaptive search method: recon, UCB1 scheduling, 1-round memory, grace branches, and redirection."""

import tempfile
import unittest
from pathlib import Path

from prismcore import cli
from prismcore.config import Config
from prismcore.orchestration.adaptive import (
    AdaptivePolicy,
    changed_line_ratio,
    normalized_reward,
    unified_diff_text,
)
from prismcore.orchestration.planning import preview
from prismcore.orchestration.search import Candidate, Track
from prismcore.providers.base import Reply
from prismcore.providers.scripted import Scripted
from prismcore.runtime.engine import Run, audit, fork, pause
from prismtrace.stages import format_summary, summarize, write
from prismtrace.storage import Store
from tests.support import edit, offline, workspaces
from tests.test_trace import load
from tests.test_workspace import Lines, task


def make_candidate(cid, score, code=None, status="ok", author="1", parent=None, ref=None):
    return Candidate(
        cid,
        f"{score}\n{cid}\n" if code is None else code,
        score,
        author,
        {"representation": "r", "construction": "c", "improvement": "i"},
        f"summary-{cid}",
        f"change-{cid}",
        [],
        status,
        parent,
        ref,
    )


def adaptive_cfg(**overrides):
    defaults = dict(
        method="adaptive",
        recon=True,
        k=2,
        depth=1,
        rounds=4,
        schedule="off",
        parallel=1,
        ordered=True,
    )
    return offline(**(defaults | overrides))


class PolicyUnit(unittest.TestCase):
    def test_config_validation_and_profiles(self):
        cfg = Config.profile("adaptive", tokens=5000)
        self.assertEqual(cfg.method, "adaptive")
        self.assertTrue(cfg.recon)
        self.assertIsNone(cfg.stall_rounds)
        self.assertIsNone(cfg.redirect_cooldown)

        live_bounds = dict(
            tokens=1000,
            live=True,
            model="m",
            reserve=9,
            max_response=9,
            backoff=1,
            outage=2,
            call_failures=3,
        )
        ref = Config.profile("reference", **live_bounds)
        self.assertEqual(ref.method, "polyphonic")
        self.assertFalse(ref.recon)
        with self.assertRaises(ValueError):
            Config.profile("reference", recon=True, **live_bounds)

        for bad in (
            dict(explore_weight=-0.1),
            dict(reward_decay=-0.1),
            dict(reward_decay=1.5),
            dict(speculative_grace=-1),
            dict(combine_grace=-1),
            dict(speculative_edit_ratio=-0.1),
            dict(speculative_edit_ratio=1.1),
            dict(stall_rounds=0),
            dict(stall_factor=0.0),
            dict(redirect_cooldown=0),
            dict(max_redirects=-1),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                adaptive_cfg(**bad)

    def test_normalized_reward_is_scale_invariant_for_min_and_max(self):
        self.assertAlmostEqual(normalized_reward("min", 100.0, 50.0, "ok"), 0.75)
        self.assertAlmostEqual(normalized_reward("min", 1000.0, 500.0, "ok"), 0.75)
        self.assertAlmostEqual(normalized_reward("min", 100.0, 120.0, "ok"), 0.0)
        self.assertAlmostEqual(normalized_reward("min", 0.0, -5.0, "ok"), 1.0)
        self.assertAlmostEqual(normalized_reward("max", 100.0, 150.0, "ok"), 0.75)
        self.assertAlmostEqual(normalized_reward("max", 100.0, 80.0, "ok"), 0.0)
        self.assertEqual(normalized_reward("min", 100.0, None, "runtime_error"), 0.0)

    def test_diff_and_edit_ratio_helpers(self):
        old = "a\nb\nc\nd\n"
        new = "a\nx\ny\nz\n"
        self.assertAlmostEqual(changed_line_ratio(old, new), 0.75)
        self.assertEqual(changed_line_ratio(old, old), 0.0)
        diff = unified_diff_text(old, new, "candidate.txt")
        self.assertIn("-b", diff)
        self.assertIn("+x", diff)

    def test_ucb_prefers_productive_track_and_explores_unpulled(self):
        cfg = adaptive_cfg(explore_weight=0.5, reward_decay=0.8)
        policy = AdaptivePolicy(cfg, "min")
        t1 = Track("1", {}, make_candidate("initial", 100.0))
        t2 = Track("2", {}, make_candidate("initial", 100.0))
        tracks = {"1": t1, "2": t2}

        # Give track 1 one strong improvement; track 2 has round==0 so UCB infinity explores track 2 first.
        c1 = make_candidate("1:1", 50.0, author="1", parent="initial")
        t1.record(c1, "min")
        policy.record_attempt(t1, c1, make_candidate("initial", 100.0), None, local_gain=True)
        self.assertEqual([t.name for t in policy.order([t1, t2], tracks)], ["2", "1"])

        # Track 2 fails to improve on its pull; now track 1 has higher UCB priority.
        c2 = make_candidate("2:1", 100.0, author="2", parent="initial")
        t2.record(c2, "min")
        policy.record_attempt(t2, c2, make_candidate("initial", 100.0), None, local_gain=False)
        self.assertEqual([t.name for t in policy.order([t1, t2], tracks)], ["1", "2"])

    def test_dynamic_stall_threshold_and_cooldown_adapt_to_cadence(self):
        cfg = adaptive_cfg(stall_rounds=None, redirect_cooldown=None, stall_factor=2.0)
        policy = AdaptivePolicy(cfg, "min")
        # Before observations, cadence defaults to 1.0 -> ceil(2.0 * 1.0) = 2, cooldown = 1.
        self.assertEqual(policy.stall_threshold(), 2)
        self.assertEqual(policy.cooldown_rounds(), 1)

        # Fast cadence (improvements every 1 round): stall_threshold=2, cooldown=1.
        policy.intervals = [1, 1, 1]
        self.assertEqual(policy.stall_threshold(), 2)
        self.assertEqual(policy.cooldown_rounds(), 1)

        # Slow cadence (improvements every 3 rounds): stall_threshold scales to 6, cooldown to 3.
        policy.intervals = [3, 3, 3]
        self.assertEqual(policy.stall_threshold(), 6)
        self.assertEqual(policy.cooldown_rounds(), 3)

        # Explicit overrides take precedence.
        override = AdaptivePolicy(adaptive_cfg(stall_rounds=5, redirect_cooldown=4), "min")
        override.intervals = [1, 1, 1]
        self.assertEqual(override.stall_threshold(), 5)
        self.assertEqual(override.cooldown_rounds(), 4)

    def test_speculative_and_combine_grace_and_single_round_memory(self):
        cfg = adaptive_cfg(speculative_grace=2, combine_grace=1, speculative_edit_ratio=0.5)
        policy = AdaptivePolicy(cfg, "min")
        base = make_candidate("initial", 100.0, code="100\na\nb\nc\n")
        track = Track("1", {}, base)

        # Round 1: large rewrite fails evaluation -> triggers speculative grace (2 rounds).
        draft1 = make_candidate("1:1", None, code="999\nx\ny\nz\n", status="runtime_error", parent="initial")
        track.record(draft1, "min")
        policy.record_attempt(track, draft1, base, None, local_gain=False)
        self.assertTrue(policy.in_speculative("1"))
        self.assertEqual(policy.select(track)[0].id, "1:1")
        self.assertEqual(policy.last_attempt["1"].id, "1:1")

        # Round 2: still fails -> grace decrements to 1, parent advances to 1:2, memory rotates to 1:2 only.
        draft2 = make_candidate("1:2", None, code="999\nx\ny\nw\n", status="runtime_error", parent="1:1")
        track.record(draft2, "min")
        policy.record_attempt(track, draft2, draft1, None, local_gain=False)
        self.assertTrue(policy.in_speculative("1"))
        self.assertEqual(policy.last_attempt["1"].id, "1:2")
        self.assertEqual(policy.select(track)[0].id, "1:2")

        # Round 3: still fails -> grace expires, reverts to track.best ("initial").
        draft3 = make_candidate("1:3", None, code="999\nx\ny\nq\n", status="runtime_error", parent="1:2")
        track.record(draft3, "min")
        policy.record_attempt(track, draft3, draft2, None, local_gain=False)
        self.assertFalse(policy.in_speculative("1"))
        self.assertEqual(policy.select(track)[0].id, "initial")

        # Combine grace: non-improving combine gets 1 extra refinement round.
        ref = make_candidate("2:1", 80.0, code="80\nr\n")
        comb = make_candidate("1:4", 110.0, code="110\nm\n", parent="initial", ref="2:1")
        track.record(comb, "min")
        policy.record_attempt(track, comb, base, ref, local_gain=False)
        self.assertTrue(policy.in_speculative("1"))
        self.assertEqual(policy.speculative["1"].kind, "combine")
        self.assertEqual(policy.select(track)[0].id, "1:4")

    def test_frontier_deduplicates_identical_artifacts(self):
        policy = AdaptivePolicy(adaptive_cfg(k=3, depth=1), "min")
        tracks = {
            "1": Track("1", {}, make_candidate("1:1", 100.0, code="100\n")),
            "2": Track("2", {}, make_candidate("2:1", 50.0, code="50\nshared\n")),
            "3": Track("3", {}, make_candidate("3:1", 50.0, code="50\nshared\n")),
            "4": Track("4", {}, make_candidate("4:1", 70.0, code="70\nother\n")),
        }
        slots = policy.frontier(tracks, exclude="1")
        self.assertEqual(list(slots.keys()), ["2", "4"])
        self.assertEqual([c.score for c in slots.values()], [50.0, 70.0])


class AdaptiveRuns(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def run_adaptive(self, cfg, script=None, name="run"):
        path = self.root / name
        report = Run(path, cfg, task(), Scripted(seed=cfg.seed, script=script), scorer=Lines()).execute()
        self.assertEqual(report, audit(path))
        return path, report

    def test_recon_runs_first_propagates_analysis_and_no_notebook_exists(self):
        seen_order = []

        def script(req, work, cancel):
            seen_order.append((req.role, req.actor, req.round))
            # Never create or inject any persistent research notebook.
            self.assertNotIn("context/notebook.md", req.files)
            if work is not None:
                self.assertFalse((work / "context" / "notebook.md").exists())
            if req.role == "worker":
                val = float((work / req.artifact).read_text().splitlines()[0])
                # Round 1 improves to 95; round 2 regresses to 98 so round 3 sees last_attempt != parent!
                if req.actor == "1" and req.round == 2:
                    return edit(req, work, "98\n1:2\n")
                return edit(req, work, f"{val - 5}\n{req.actor}:{req.round}\n")
            return None

        cfg = adaptive_cfg(
            k=2,
            depth=1,
            rounds=4,
            schedule="rounds",
            levels={1: [1]},
            speculative_grace=0,
            combine_grace=0,
        )
        path, report = self.run_adaptive(cfg, script=script)

        self.assertEqual(seen_order[0], ("recon", "recon", 0))
        self.assertEqual(seen_order[1], ("root", "root", 0))
        self.assertIn("Bottlenecks", report["analysis"])
        self.assertEqual(report["calls"]["recon"], 1)
        self.assertIn("redirect", report["calls"])

        store = Store(path)
        # Root is tool-free, so analysis is inlined in its prompt; agent roles receive context/analysis.md.
        for ws in workspaces(store, "root"):
            self.assertIn("Bottlenecks", ws["prompt"])
        for role in ("receiver", "worker"):
            for ws in workspaces(store, role):
                self.assertIn("Bottlenecks", ws["files"].get("context/analysis.md", ""))
                self.assertNotIn("context/notebook.md", ws["files"])

        # Round 1 has no last_attempt; round 3 sees round 2's failed/regressed attempt (1:2) + diff,
        # and round 4 sees round 3 (or none if round 3 became parent), never accumulating older rounds.
        t1_calls = sorted(
            [c for c in workspaces(store, "worker") if c["actor"] == "1"],
            key=lambda c: c["round"],
        )
        self.assertNotIn("context/last_attempt/record.json", t1_calls[0]["files"])
        self.assertIn("1:2", t1_calls[2]["files"]["context/last_attempt/record.json"])
        self.assertIn("context/last_attempt/diff.patch", t1_calls[2]["files"])
        self.assertNotIn("1:1", t1_calls[2]["files"]["context/last_attempt/record.json"])
        self.assertNotIn("context/last_attempt/record.json", t1_calls[3]["files"])

    def test_recon_degrades_gracefully_on_output_error(self):
        def broken_recon(req, work, cancel):
            if req.role == "recon":
                return Reply({"wrong": True}, [dict(input=5, output=5)])
            if req.role == "worker":
                val = float((work / req.artifact).read_text().splitlines()[0])
                return edit(req, work, f"{val - 2}\n{req.actor}:{req.round}\n")
            return None

        cfg = adaptive_cfg(k=2, depth=1, rounds=2, recon=True)
        path, report = self.run_adaptive(cfg, script=broken_recon)
        self.assertEqual(report["analysis"], "")
        self.assertEqual(report["stop"], "rounds")
        self.assertEqual(report["calls"]["worker"], 4)

    def test_speculative_grace_end_to_end(self):
        def script(req, work, cancel):
            if req.role == "worker":
                if req.round == 1:
                    # Large rewrite (> 50% lines changed) that fails evaluation (non-numeric first line).
                    return edit(req, work, "broken\nrewrite-line-1\nrewrite-line-2\nrewrite-line-3\n")
                if req.round == 2:
                    # Active speculative branch: prompt explains grace, track_best is exposed, artifact is draft.
                    self.assertIn("# Active Branch", req.prompt)
                    self.assertIn("speculative rewrite", req.prompt)
                    self.assertIn(f"context/track_best/{req.artifact}", req.files)
                    self.assertTrue((work / req.artifact).read_text().startswith("broken"))
                    return edit(req, work, "broken-still\nrewrite-line-1\nrewrite-line-2\n")
                if req.round == 3:
                    # Grace (1 round) expired after round 2 -> workspace reverted to initial (100),
                    # and context/last_attempt exposes round 2's failed draft!
                    self.assertNotIn("# Active Branch", req.prompt)
                    self.assertIn("context/last_attempt/record.json", req.files)
                    self.assertTrue((work / req.artifact).read_text().startswith("100"))
                    return edit(req, work, "80\nrecovered\n")
            return None

        cfg = adaptive_cfg(
            k=1,
            depth=0,
            rounds=3,
            recon=False,
            directions=False,
            speculative_grace=1,
            speculative_edit_ratio=0.5,
        )
        path, report = self.run_adaptive(cfg, script=script)
        self.assertEqual(report["winner"]["score"], 80.0)
        rows = load(path)["worker_rounds"]["records"]
        self.assertEqual([r["parent"] for r in rows], ["initial", "solo:1", "initial"])

    def test_combine_grace_and_adaptive_receiver_prompt(self):
        def script(req, work, cancel):
            if req.role == "receiver":
                self.assertIn("mechanism", req.prompt.lower())
                slots = sorted(
                    p.split("/")[1]
                    for p in req.files
                    if p.startswith("offers/") and p.endswith("/record.json")
                )
                return Reply(
                    {
                        "decisions": [
                            {
                                "slot": slot,
                                "action": "combine" if i == 0 and req.actor == "1" else "ignore",
                                "reason": "merge",
                                "note": "Keep mechanism A from offer"
                                if i == 0 and req.actor == "1"
                                else None,
                            }
                            for i, slot in enumerate(slots)
                        ]
                    },
                    [dict(input=10, output=10)],
                )
            if req.role == "worker":
                if req.actor == "2":
                    val = float((work / req.artifact).read_text().splitlines()[0])
                    return edit(req, work, f"{val - 20}\nfrom-2:{req.round}\n")
                # Track 1: round 2 is the combine attempt (temporarily regresses), round 3 gets combine grace!
                if req.round == 2:
                    return edit(req, work, "95\npartial-combine\n")
                if req.round == 3:
                    self.assertIn("# Active Branch", req.prompt)
                    self.assertIn("combination", req.prompt)
                    return edit(req, work, "55\nfinished-combine\n")
                return edit(req, work, "90\nfrom-1\n")
            return None

        cfg = adaptive_cfg(
            k=2,
            depth=1,
            rounds=3,
            recon=False,
            schedule="rounds",
            levels={1: [1]},
            combine_grace=1,
            speculative_grace=0,
        )
        path, report = self.run_adaptive(cfg, script=script)
        t1_rows = [r for r in load(path)["worker_rounds"]["records"] if r["track"] == "1"]
        # Each of two tracks keeps its own family, so round 2 starts from 1:1 with the stronger 2:1 as its
        # reference (1:2=95). Round 3 refines 1:2 through the combine grace and reaches 55.
        self.assertEqual((t1_rows[1]["parent"], t1_rows[1]["reference"]), ("1:1", "2:1"))
        self.assertEqual(t1_rows[2]["parent"], "1:2")
        self.assertEqual(t1_rows[2]["score"], 55.0)

    def test_dynamic_redirection_respawns_stalled_track_from_frontier_and_traces(self):
        def script(req, work, cancel):
            if req.role == "worker":
                if req.actor != "1.1":
                    val = float((work / req.artifact).read_text().splitlines()[0])
                    step = 15 if req.actor == "2.2" else 5
                    return edit(req, work, f"{val - step}\nfrom {req.actor}:{req.round}\n")
                # Track 1.1 never improves on its own until redirected to seed from track 2.2!
                val = float((work / req.artifact).read_text().splitlines()[0])
                if val < 100:
                    return edit(req, work, f"{val - 5}\nrespawned:{req.round}\n")
                return edit(req, work, "100\nstalled\n")
            if req.role == "redirect":
                self.assertIn("frontier/2.2/record.json", req.files)
                return Reply(
                    {
                        "diagnosis": "Track 1.1 plateaued at 100 while track 2.2 reached a lower score.",
                        "direction": {
                            "representation": "Respawned representation",
                            "construction": "Respawned construction",
                            "improvement": "Respawned improvement",
                        },
                        "seed": "2.2",
                    },
                    [dict(input=12, output=12)],
                )
            return None

        cfg = adaptive_cfg(
            k=2,
            depth=2,
            rounds=6,
            recon=True,
            schedule="off",
            stall_rounds=3,
            redirect_cooldown=3,
            max_redirects=1,
            speculative_grace=0,
        )
        path, report = self.run_adaptive(cfg, script=script)
        self.assertEqual(report["calls"]["redirect"], 1)
        self.assertEqual(len(report["redirections"]), 1)
        redir = report["redirections"][0]
        self.assertEqual(redir["track"], "1.1")
        self.assertEqual(redir["seed"], "2.2")
        self.assertTrue(redir["seed_id"].startswith("2.2:"))

        # Track 1.1 should have improved after respawning from track 2.2's frontier candidate!
        t1_best = min(
            r["score"]
            for r in load(path)["worker_rounds"]["records"]
            if r["track"] == "1.1" and r["score"] is not None
        )
        self.assertLess(t1_best, 100.0)

        # PrismTrace stages and summary reflect redirections cleanly.
        write(path)
        dirs = load(path)["directions"]
        self.assertEqual(len(dirs["redirections"]), 1)
        summary = summarize(path)
        self.assertEqual(len(summary["redirections"]), 1)
        self.assertIn("redirect", summary["roles"])
        self.assertIn("recon", summary["roles"])
        text = format_summary(summary)
        self.assertIn("Redirections (1):", text)
        self.assertIn("seed=2.2", text)

    def test_pause_resume_and_fork_preserve_adaptive_replay_and_tuning_knobs(self):
        path = self.root / "pausable"
        cfg = adaptive_cfg(k=2, depth=1, rounds=4, recon=True, stall_rounds=3, max_redirects=2)

        def pausing_script(req, work, cancel):
            if req.role == "worker" and req.round == 2:
                pause(path)
            if req.role == "worker":
                val = float((work / req.artifact).read_text().splitlines()[0])
                return edit(req, work, f"{val - 5}\n{req.actor}:{req.round}\n")
            return None

        first = Run(path, cfg, task(), Scripted(script=pausing_script), scorer=Lines()).execute()
        self.assertEqual(first["stop"], "paused")
        self.assertEqual(first, audit(path))

        resumed = Run.resume(path, task=task(), provider=Scripted(), scorer=Lines()).execute()
        self.assertEqual(resumed["stop"], "rounds")
        self.assertEqual(resumed, audit(path))

        # Fork allows changing adaptive knobs (explore_weight, max_redirects) and rejects recon/method changes.
        forked_path = self.root / "forked"
        fork(path, forked_path, rounds=5, explore_weight=1.2, max_redirects=3)
        forked = Run.resume(forked_path, task=task(), provider=Scripted(), scorer=Lines()).execute()
        self.assertEqual(forked["stop"], "rounds")
        self.assertEqual(forked, audit(forked_path))

        with self.assertRaises(ValueError):
            fork(path, self.root / "bad_fork", recon=False)

    def test_preview_cli_and_polyphonic_backward_compatibility(self):
        # Preview includes recon/redirect only when enabled (redirect count is dynamic -> None).
        p_adapt = preview(adaptive_cfg(recon=True))
        self.assertEqual(p_adapt["calls"]["recon"], 1)
        self.assertIsNone(p_adapt["calls"]["redirect"])
        p_poly = preview(offline(k=2, depth=1, rounds=2))
        self.assertNotIn("recon", p_poly["calls"])
        self.assertNotIn("redirect", p_poly["calls"])

        # Polyphonic report stays free of adaptive-only fields.
        poly_path = self.root / "poly"
        poly_report = Run(
            poly_path, offline(k=2, depth=1, rounds=2), task(), Scripted(), scorer=Lines()
        ).execute()
        self.assertNotIn("analysis", poly_report)
        self.assertNotIn("redirections", poly_report)
        self.assertNotIn("recon", poly_report["calls"])
        self.assertNotIn("redirect", poly_report["calls"])

        # CLI parses adaptive flags and runs cleanly.
        cli_run = self.root / "cli_adaptive"
        args = cli.parser().parse_args(
            [
                "run",
                str(cli_run),
                "--profile",
                "adaptive",
                "--k",
                "2",
                "--depth",
                "1",
                "--rounds",
                "2",
                "--tokens",
                "100000",
                "--explore-weight",
                "0.7",
                "--stall-factor",
                "1.8",
                "--max-redirects",
                "1",
            ]
        )
        out = cli.execute(args)
        self.assertEqual(out["stop"], "rounds")
        self.assertEqual(out, audit(cli_run))


if __name__ == "__main__":
    unittest.main()
