"""The search policy: the analysis, track order, what a track does next, grace branches and redirects."""

import tempfile
import unittest
from pathlib import Path

from prismcore.orchestration.planning import preview
from prismcore.orchestration.policy import (
    EXPLORE,
    OPTIMIZE,
    REDIRECT,
    Policy,
    changed_line_ratio,
    unified_diff_text,
)
from prismcore.orchestration.search import Candidate, Track
from prismcore.providers.base import Reply
from prismcore.providers.scripted import Scripted
from prismcore.runtime.engine import METHODS, Run, audit, fork, pause
from prismtrace.serialization import parse
from prismtrace.stages import format_summary, summarize, write
from prismtrace.storage import Store
from tests import FIXTURES
from tests.support import edit, ignore_all, offline, rounds, workspaces
from tests.test_trace import load
from tests.test_workspace import Lines, task


def make_candidate(cid, score, code=None, status="ok", author="1", parent=None, ref=None, **fields):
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
        **fields,
    )


def attempt(policy, track, candidate, parent, reference=None, local=False):
    """One round, measured from the track's best."""
    base = track.best if track.best is not candidate else parent
    return policy.record_attempt(track, candidate, parent, reference, base, 100, local, local)


def small(**settings):
    """Two tracks that take turns and never stall, unless a test says otherwise."""
    return offline(**(dict(k=2, depth=1, parallel=1, tokens=1_000_000, stall_rounds=99) | settings))


class PolicyUnit(unittest.TestCase):
    def test_config_validation(self):
        for bad in (
            dict(explore_weight=-0.1),
            dict(reward_decay=-0.1),
            dict(reward_decay=1.5),
            dict(speculative_grace=-1),
            dict(combine_grace=-1),
            dict(speculative_edit_ratio=-0.1),
            dict(speculative_edit_ratio=1.1),
            dict(stall_rounds=0),
            dict(worth=0.5),
            dict(stall_rounds=None),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                small(**bad)

    def test_diff_and_edit_ratio_helpers(self):
        old = "a\nb\nc\nd\n"
        new = "a\nx\ny\nz\n"
        self.assertAlmostEqual(changed_line_ratio(old, new), 0.75)
        self.assertEqual(changed_line_ratio(old, old), 0.0)
        diff = unified_diff_text(old, new, "candidate.txt")
        self.assertIn("-b", diff)
        self.assertIn("+x", diff)

    def test_ucb_prefers_productive_track_and_explores_unpulled(self):
        cfg = small(explore_weight=0.5, reward_decay=0.8)
        policy = Policy(cfg, "min")
        t1 = Track("1", {}, make_candidate("initial", 100.0))
        t2 = Track("2", {}, make_candidate("initial", 100.0))
        tracks = {"1": t1, "2": t2}

        # Give track 1 one strong improvement; track 2 has round==0 so UCB infinity explores track 2 first.
        c1 = make_candidate("1:1", 50.0, author="1", parent="initial")
        t1.record(c1, "min")
        attempt(policy, t1, c1, make_candidate("initial", 100.0), local=True)
        self.assertEqual([t.name for t in policy.order([t1, t2], tracks)], ["2", "1"])

        # Track 2 fails to improve on its pull; now track 1 has higher UCB priority.
        c2 = make_candidate("2:1", 100.0, author="2", parent="initial")
        t2.record(c2, "min")
        attempt(policy, t2, c2, make_candidate("initial", 100.0))
        self.assertEqual([t.name for t in policy.order([t1, t2], tracks)], ["1", "2"])

    def test_speculative_and_combine_grace_and_single_round_memory(self):
        cfg = small(speculative_grace=2, combine_grace=1, speculative_edit_ratio=0.5)
        policy = Policy(cfg, "min")
        base = make_candidate("initial", 100.0, code="100\na\nb\nc\n")
        track = Track("1", {}, base)

        # Round 1: large rewrite fails evaluation -> triggers speculative grace (2 rounds).
        draft1 = make_candidate("1:1", None, code="999\nx\ny\nz\n", status="runtime_error", parent="initial")
        track.record(draft1, "min")
        attempt(policy, track, draft1, base)
        self.assertTrue(policy.in_speculative("1"))
        self.assertEqual(policy.select(track)[0].id, "1:1")
        self.assertEqual(policy.last_attempt["1"].id, "1:1")

        # Round 2: still fails -> grace decrements to 1, parent advances to 1:2, memory rotates to 1:2 only.
        draft2 = make_candidate("1:2", None, code="999\nx\ny\nw\n", status="runtime_error", parent="1:1")
        track.record(draft2, "min")
        attempt(policy, track, draft2, draft1)
        self.assertTrue(policy.in_speculative("1"))
        self.assertEqual(policy.last_attempt["1"].id, "1:2")
        self.assertEqual(policy.select(track)[0].id, "1:2")

        # Round 3: still fails -> grace expires, reverts to track.best ("initial").
        draft3 = make_candidate("1:3", None, code="999\nx\ny\nq\n", status="runtime_error", parent="1:2")
        track.record(draft3, "min")
        attempt(policy, track, draft3, draft2)
        self.assertFalse(policy.in_speculative("1"))
        self.assertEqual(policy.select(track)[0].id, "initial")

        # Combine grace: non-improving combine gets 1 extra refinement round.
        ref = make_candidate("2:1", 80.0, code="80\nr\n")
        comb = make_candidate("1:4", 110.0, code="110\nm\n", parent="initial", ref="2:1")
        track.record(comb, "min")
        attempt(policy, track, comb, base, ref)
        self.assertTrue(policy.in_speculative("1"))
        self.assertEqual(policy.speculative["1"].kind, "combine")
        self.assertEqual(policy.select(track)[0].id, "1:4")

    def test_frontier_deduplicates_identical_artifacts(self):
        policy = Policy(small(k=3), "min")
        tracks = {
            "1": Track("1", {}, make_candidate("1:1", 100.0, code="100\n")),
            "2": Track("2", {}, make_candidate("2:1", 50.0, code="50\nshared\n")),
            "3": Track("3", {}, make_candidate("3:1", 50.0, code="50\nshared\n")),
            "4": Track("4", {}, make_candidate("4:1", 70.0, code="70\nother\n")),
        }
        slots = policy.frontier(tracks["1"], tracks)
        self.assertEqual(list(slots.keys()), ["2", "4"])
        self.assertEqual([c.score for c in slots.values()], [50.0, 70.0])
        # A track is only sent to a candidate that beats its own.
        self.assertEqual(list(policy.frontier(tracks["4"], tracks)), ["2"])
        self.assertEqual(policy.frontier(tracks["2"], tracks), {})


class Turns(unittest.TestCase):
    """Every switch between exploring, optimizing and redirecting."""

    def setUp(self):
        """Nine tracks with the scores of the fixture. The three best are C3, B2 and C1."""
        data = parse((FIXTURES / "exchange.json").read_text())
        self.policy = Policy(offline(speculative_grace=0), data["metric"])
        self.tracks = {
            name: Track(name, {}, make_candidate(f"{name}:1", score, author=name, session=f"session {name}"))
            for name, score in data["snapshot"].items()
        }

    def turn(self, name, **args):
        return self.policy.turn(self.tracks[name], self.tracks, **args)

    def attempt(self, name, kind=EXPLORE, score=None, status="ok", reference=None):
        """One round from the track's best. Without a score it is as good as the best, which is weak."""
        track = self.tracks[name]
        start = track.best
        cid = f"{name}:{track.round + 2}"
        new = make_candidate(
            cid,
            (score or start.score) if status == "ok" else None,
            status=status,
            author=name,
            parent=start.id,
            gain=start.score - (score or start.score),
            kind=kind,
            session=f"session {cid}",
        )
        local = track.record(new, "min")
        return self.policy.record_attempt(track, new, start, reference, start, 100, local, False)

    def stall(self, *names):
        for name in names:
            self.attempt(name)
            self.assertEqual(self.turn(name), EXPLORE)
            self.attempt(name)

    def test_every_track_starts_by_exploring(self):
        self.assertEqual({self.turn(name) for name in self.tracks}, {EXPLORE})

    def test_a_stalled_track_optimizes_if_it_is_among_the_k_best(self):
        self.stall(*self.tracks)
        found = {name for name in self.tracks if self.turn(name) == OPTIMIZE}
        self.assertEqual(found, {"C3", "B2", "C1"})
        self.assertEqual({self.turn(name) for name in self.tracks.keys() - found}, {REDIRECT})

    def test_the_first_name_wins_a_tie_for_the_last_place(self):
        self.tracks["A1"].best = make_candidate("A1:1", 99, author="A1", session="s")
        self.stall("A1", "C1")
        self.assertEqual((self.turn("A1"), self.turn("C1")), (OPTIMIZE, REDIRECT))

    def test_a_round_that_is_worth_it_starts_the_count_again(self):
        self.attempt("C3")
        self.assertEqual(self.attempt("C3", score=80), "ordinary")
        self.attempt("C3")
        self.assertEqual(self.turn("C3"), EXPLORE)
        self.attempt("C3")
        self.assertEqual(self.turn("C3"), OPTIMIZE)

    def test_an_open_branch_or_combination_is_finished_first(self):
        for name, expected in (("C3", OPTIMIZE), ("A2", REDIRECT)):
            with self.subTest(name):
                self.stall(name)
                track = self.tracks[name]
                track.pair = (track.best, track.best, "note", ("OURS", "OFFER"))
                self.assertEqual(self.turn(name), EXPLORE)
                track.pair = None
                # A combination that gained nothing opens a branch of one more round.
                self.attempt(name, reference=track.best)
                self.assertEqual(self.turn(name), EXPLORE)
                self.attempt(name)
                self.assertEqual(self.turn(name), expected)

    def test_optimizing_goes_on_while_it_improves_the_best(self):
        self.stall("C1")
        self.attempt("C1", OPTIMIZE, 98.9)
        # It goes on even when other tracks have passed it since.
        self.tracks["A1"].best = make_candidate("A1:9", 1, author="A1")
        self.tracks["A2"].best = make_candidate("A2:9", 1, author="A2")
        self.assertEqual(self.turn("C1"), OPTIMIZE)
        self.attempt("C1", OPTIMIZE, 98.8)
        self.assertEqual(self.turn("C1"), OPTIMIZE)
        self.attempt("C1", OPTIMIZE)
        self.assertEqual(self.turn("C1"), REDIRECT)
        self.policy.mark_redirected(self.tracks["C1"])
        self.assertEqual(self.turn("C1"), EXPLORE)
        self.attempt("C1")
        self.assertEqual(self.turn("C1"), EXPLORE)

    def test_a_worse_or_broken_optimize_round_ends_optimizing(self):
        for name, args in (("C3", dict(score=500)), ("B2", dict(status="provider_error"))):
            with self.subTest(name):
                self.stall(name)
                self.policy.cfg = offline(speculative_grace=2)
                self.attempt(name, OPTIMIZE, **args)
                self.policy.cfg = offline(speculative_grace=0)
                self.assertEqual(self.turn(name), REDIRECT)
                # It opens no branch and asks for no offers.
                self.assertFalse(self.policy.in_speculative(name))
        self.assertNotIn("C3:4", [candidate.id for _, candidate in self.policy.signals])

    def test_one_version_is_optimized_once_at_a_time(self):
        self.stall("C3")
        artifact = self.tracks["C3"].best.artifact
        self.assertEqual(self.turn("C3", optimizing={artifact}), REDIRECT)
        self.assertEqual(self.turn("C3", optimizing={"another"}), OPTIMIZE)

    def test_a_version_without_a_session_is_not_optimized(self):
        best = self.tracks["C3"].best
        self.tracks["C3"].best = make_candidate("C3:1", best.score, code=best.artifact, author="C3")
        self.stall("C3")
        self.assertEqual(self.turn("C3"), REDIRECT)

    def test_a_single_track_explores_again_instead_of_a_redirect(self):
        self.policy = Policy(offline("solo", speculative_grace=0), "min")
        self.tracks = {"solo": Track("solo", {}, make_candidate("solo:1", 50, author="solo", session="s"))}
        self.stall("solo")
        self.assertEqual(self.turn("solo"), OPTIMIZE)
        self.assertEqual(self.turn("solo", optimizing={self.tracks["solo"].best.artifact}), EXPLORE)
        self.attempt("solo", OPTIMIZE, 49)
        self.assertEqual(self.turn("solo"), OPTIMIZE)
        self.attempt("solo", OPTIMIZE)
        self.assertEqual(self.turn("solo"), EXPLORE)
        # The count starts again, so it takes two more weak rounds to optimize again.
        self.stall("solo")
        self.assertEqual(self.turn("solo"), OPTIMIZE)


class Runs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def run_case(self, cfg, number, script=None):
        path = self.root / "run"
        with rounds(number):
            report = Run(path, cfg, task(), Scripted(cfg.seed, script), scorer=Lines()).execute()
        self.assertEqual(report, audit(path))
        return path, report

    def test_the_analysis_runs_first_and_every_role_reads_it(self):
        seen_order = []

        def script(req, work, cancel):
            seen_order.append((req.role, req.actor, req.round))
            if req.role == "worker":
                val = float((work / req.artifact).read_text().splitlines()[0])
                # Round 1 improves to 95; round 2 regresses to 98 so round 3 sees last_attempt != parent!
                if req.actor == "1" and req.round == 2:
                    return edit(req, work, "98\n1:2\n")
                return edit(req, work, f"{val - 5}\n{req.actor}:{req.round}\n")
            return None

        cfg = small(speculative_grace=0, combine_grace=0)
        path, report = self.run_case(cfg, 4, script)

        self.assertEqual(seen_order[0], ("recon", "recon", 0))
        self.assertEqual(seen_order[1], ("root", "root", 0))
        self.assertIn("Bottlenecks", report["analysis"])
        self.assertEqual(report["calls"]["recon"], 1)

        store = Store(path)
        # Root is tool-free, so analysis is inlined in its prompt; agent roles receive context/analysis.md.
        for ws in workspaces(store, "root"):
            self.assertIn("Bottlenecks", ws["prompt"])
        for role in ("receiver", "worker"):
            for ws in workspaces(store, role):
                if role == "worker" and ws["step"] != 1:
                    continue
                self.assertIn("Bottlenecks", ws["files"].get("context/analysis.md", ""))

        # Round 1 has no last_attempt; round 3 sees round 2's failed/regressed attempt (1:2) + diff,
        # and round 4 sees round 3 (or none if round 3 became parent), never accumulating older rounds.
        t1_calls = sorted(
            [c for c in workspaces(store, "worker") if c["actor"] == "1" and c["step"] == 1],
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

        path, report = self.run_case(small(), 2, broken_recon)
        self.assertEqual(report["analysis"], "")
        self.assertEqual(report["calls"]["worker"], 4)

    def test_speculative_grace_end_to_end(self):
        def script(req, work, cancel):
            if req.role == "worker":
                if req.round == 1:
                    # Large rewrite (> 50% lines changed) that fails evaluation (non-numeric first line).
                    return edit(req, work, "broken\nrewrite-line-1\nrewrite-line-2\nrewrite-line-3\n")
                if req.round == 2:
                    if req.step == 1:
                        # Active speculative branch: prompt explains grace, track_best is exposed, artifact is draft.
                        self.assertIn("continue the unfinished rewrite", req.prompt)
                        self.assertIn(f"context/track_best/{req.artifact}", req.files)
                        self.assertTrue((work / req.artifact).read_text().startswith("broken"))
                    return edit(req, work, "broken-still\nrewrite-line-1\nrewrite-line-2\n")
                if req.round == 3:
                    # Grace (1 round) expired after round 2 -> workspace reverted to initial (100),
                    # and context/last_attempt exposes round 2's failed draft!
                    self.assertNotIn("continue the unfinished rewrite", req.prompt)
                    self.assertIn("context/last_attempt/record.json", req.files)
                    self.assertTrue((work / req.artifact).read_text().startswith("100"))
                    return edit(req, work, "80\nrecovered\n")
            return None

        cfg = small(k=1, depth=0, speculative_grace=1, speculative_edit_ratio=0.5)
        path, report = self.run_case(cfg, 3, script)
        self.assertEqual(report["winner"]["score"], 80.0)
        rows = load(path)["worker_rounds"]["records"]
        self.assertEqual([r["parent"] for r in rows], ["initial", "solo:1", "initial"])

    def test_combine_grace_and_receiver_prompt(self):
        def script(req, work, cancel):
            if req.role == "receiver":
                self.assertIn("How you weigh the offers is your judgment.", req.prompt)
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
                # Track 1 gets nowhere in rounds 2 and 3, so it sees the idea of track 2. Round 4 is the
                # combine attempt (temporarily regresses) and round 5 gets combine grace!
                if req.round in (2, 3):
                    return edit(req, work, f"90\nno-gain {req.round}\n")
                if req.round == 4:
                    return edit(req, work, "95\npartial-combine\n")
                if req.round == 5:
                    if req.step == 1:
                        self.assertIn("continue the unfinished combination", req.prompt)
                    return edit(req, work, "55\nfinished-combine\n")
                return edit(req, work, "90\nfrom-1\n")
            return None

        cfg = small(combine_grace=1, speculative_grace=0, explore_fixes=0)
        path, report = self.run_case(cfg, 5, script)
        t1_rows = [r for r in load(path)["worker_rounds"]["records"] if r["track"] == "1"]
        # Each of two tracks keeps its own family, so round 4 starts from 1:1 with the stronger 2:2 as its
        # reference (1:4=95). Round 5 refines 1:4 through the combine grace and reaches 55.
        self.assertEqual((t1_rows[3]["parent"], t1_rows[3]["reference"]), ("1:1", "2:2"))
        self.assertEqual(t1_rows[4]["parent"], "1:4")
        self.assertEqual(t1_rows[4]["score"], 55.0)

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
            if req.role == "receiver":
                return ignore_all(work)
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

        cfg = small(depth=2, stall_rounds=3, speculative_grace=0)
        path, report = self.run_case(cfg, 6, script)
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

    def test_pause_resume_and_fork_with_other_settings(self):
        path = self.root / "pausable"

        def script(req, work, cancel):
            if req.role == "worker":
                val = float((work / req.artifact).read_text().splitlines()[0])
                return edit(req, work, f"{val - 5}\n{req.actor}:{req.round}\n")

        def pausing(req, work, cancel):
            if req.role == "worker" and req.round == 2:
                pause(path)
            return script(req, work, cancel)

        first = Run(
            path, small(tokens=1500, stall_rounds=3), task(), Scripted(script=pausing), scorer=Lines()
        ).execute()
        self.assertEqual((first["stop"], first), ("paused", audit(path)))
        resumed = Run.resume(path, provider=Scripted(script=script), scorer=Lines()).execute()
        self.assertEqual((resumed["stop"], resumed), ("tokens", audit(path)))

        forked_path = self.root / "forked"
        fork(path, forked_path, tokens=500, explore_weight=1.2, stall_rounds=1)
        forked = Run.resume(forked_path, provider=Scripted(script=script), scorer=Lines()).execute()
        self.assertEqual((forked["stop"], forked), ("tokens", audit(forked_path)))
        with self.assertRaisesRegex(ValueError, "search identity"):
            fork(path, self.root / "bad_fork", k=3)

    def test_the_preview_and_the_sources_of_the_method(self):
        plan = preview(small())
        self.assertEqual((plan["tracks"], plan["calls"]), (2, dict(recon=1, root=1, group=0)))
        self.assertEqual(METHODS["policy"], "orchestration/policy.py")


if __name__ == "__main__":
    unittest.main()
