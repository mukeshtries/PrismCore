"""The two kinds of worker round in whole runs: what each one is given, when a track switches, and how a round
that stopped half-way goes on."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from prismcore.evaluation.task import demo
from prismcore.orchestration.policy import EXPLORE, OPTIMIZE
from prismcore.providers.base import Reply, reopen
from prismcore.providers.scripted import Scripted
from prismcore.runtime.engine import Run, audit, fork, pause
from prismcore.workers.outline import outline
from prismtrace.stages import format_summary, summarize, write
from prismtrace.storage import Store
from tests.support import edit, ignore_all, offline, reply, rounds, workspaces
from tests.test_trace import load
from tests.test_workspace import Lines, task

TRACKS = "1.1", "1.2", "2.1", "2.2"


def steps(gains, req, work):
    """The first rounds score 50, 51, 52 and 53. A later one gains nothing unless `gains` names it."""
    if req.role == "receiver":
        return ignore_all(work)
    if req.role != "worker":
        return None
    first = 50 + TRACKS.index(req.actor) if req.actor in TRACKS else 50
    value = float((work / req.artifact).read_text().splitlines()[0])
    gain = gains.get(f"{req.actor}:{req.round}", 0) if req.step == 1 else 0
    value = first if req.round == 1 else value - gain
    return edit(req, work, f"{value:g}\n{req.actor}:{req.round}\n")


def crash(path, kind):
    """Run one track until its first round of this kind has done half of its work, and then die."""

    def script(req, work, cancel):
        if req.kind == kind:
            (work / req.artifact).write_text("49\nhalf\n")
            os._exit(7)
        return steps({}, req, work)

    Run(path, offline("solo", speculative_grace=0), task(), Scripted(script=script), scorer=Lines()).execute()


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve() / "run"

    def execute(self, script, number, profile=None, resume=False, **settings):
        """Run until every track has had this many rounds. A dict is the table of gains for `steps`."""
        play = script if callable(script) else lambda req, work, cancel: steps(script, req, work)
        args = dict(provider=Scripted(script=play), scorer=Lines())
        with rounds(number):
            if resume:
                run = Run.resume(self.path, **args)
            else:
                size = {} if profile else dict(k=2, depth=2)
                settings = size | dict(speculative_grace=0, tokens=1_000_000) | settings
                run = Run(self.path, offline(profile, **settings), task(), **args)
            report = run.execute()
        self.assertEqual(report, audit(self.path))
        return report

    def starts(self, *tracks):
        """What each track did, in order: explore, optimize, redirect or receiver, with its round."""
        found = {}
        for op, row in Store(self.path).read():
            if op == "start" and "." in row["effect"]["actor"]:
                effect = row["effect"]
                if effect["role"] == "worker" and effect["step"] != 1:
                    continue
                what = effect["kind"] or effect["role"]
                found.setdefault(effect["actor"], []).append(f"{what} {effect['round']}")
        return [found[track] for track in tracks]

    def session(self, key):
        """What the agent of a saved session remembers: one line for every try it made."""
        folder = self.path.with_name(f"session-{key[:8]}")
        reopen(type("Saved", (), dict(session=Store(self.path).get(key))), folder)
        return (folder / "memory.txt").read_text().splitlines()

    def kinds(self, report):
        return [row["kind"] for row in report["trace"]]


class Switches(Case):
    def test_the_best_tracks_optimize_and_the_others_redirect(self):
        report = self.execute({"1.1:4": 1, "1.1:5": 1}, 7)
        first, second, *others = self.starts(*TRACKS)
        exploring = ["explore 1", "explore 2", "explore 3"]
        # 1.1 goes on optimizing while that improves its best. Its third optimize round does not.
        self.assertEqual(
            first, exploring + ["optimize 4", "optimize 5", "optimize 6", "redirect 7", "explore 7"]
        )
        self.assertEqual(second[:6], exploring + ["optimize 4", "redirect 5", "explore 5"])
        for track in others:
            self.assertEqual(track[:5], exploring + ["redirect 4", "explore 4"])
        # A redirect can move a track to another one's version. Its maker's session comes with it.
        taken = [
            c
            for c in workspaces(Store(self.path))
            if c["kind"] == OPTIMIZE and c["actor"][0] == "2" and c["step"] == 1
        ]
        self.assertTrue(taken)
        for call in taken:
            self.assertEqual(call["parent"][0], "1")
            self.assertEqual(self.session(call["session"])[-1].split()[1].rsplit(".", 1)[0], call["parent"])
        self.assertEqual(report["winner"]["id"], "1.1:5")

        write(self.path)
        stages = load(self.path)
        by_hand = {row["id"]: row["kind"] for row in report["trace"]}
        for stage in ("worker_rounds", "parent_selection", "worker_behaviour"):
            rows = stages[stage]["records"]
            self.assertEqual({f"{row['track']}:{row['round']}": row["kind"] for row in rows}, by_hand, stage)
        summary = summarize(self.path)
        self.assertEqual(
            {kind: row["rounds"] for kind, row in summary["kinds"].items()},
            {kind: self.kinds(report).count(kind) for kind in (EXPLORE, OPTIMIZE)},
        )
        self.assertEqual(summary["kinds"][OPTIMIZE]["improved_track"], 2)
        self.assertIn("Rounds: explore=", format_summary(summary))

    def test_a_single_track_goes_back_to_exploring(self):
        report = self.execute({"solo:4": 1}, 8, "solo")
        self.assertEqual(self.kinds(report), [EXPLORE] * 3 + [OPTIMIZE] * 2 + [EXPLORE] * 2 + [OPTIMIZE])
        self.assertEqual(report["calls"]["redirect"], 0)

    def test_an_open_branch_is_finished_first(self):
        report = self.execute({}, 5, "solo", speculative_grace=2, stall_rounds=1)
        rows = {row["id"]: (row["kind"], row["parent"]) for row in report["trace"]}
        # Round 2 rewrote the file without a gain, so it opened a branch of two more rounds.
        self.assertEqual(
            [rows[f"solo:{n}"] for n in range(2, 6)],
            [(EXPLORE, "solo:1"), (EXPLORE, "solo:2"), (EXPLORE, "solo:3"), (OPTIMIZE, "solo:1")],
        )

    def test_offers_wait_until_optimizing_ends(self):
        # 2.2 breaks through while 1.1 is optimizing.
        gains = {f"2.2:{n}": 1 for n in range(2, 6)} | {"2.2:6": 90}
        gains |= {f"1.1:{n}": 1 for n in range(4, 10)}
        report = self.execute(gains, 11)
        progress = {row["id"]: row["progress"] for row in report["trace"]}
        self.assertEqual(progress["2.2:6"], "breakthrough")
        offered = None
        following = []
        for op, row in Store(self.path).read():
            stop = (row.get("effect") or {}).get("stop")
            for event in stop["triggered"] if isinstance(stop, dict) else ():
                if event["time"] == "2.2:6":
                    offered = event["batches"]
            if op == "start" and offered and row["effect"]["actor"] == "1.1":
                effect = row["effect"]
                if effect["role"] == "worker" and effect["step"] != 1:
                    continue
                following.append(effect["kind"] or effect["role"])
        self.assertIn("1.1", offered)
        count = following.index("redirect")
        self.assertGreater(count, 1)
        self.assertEqual(following[:count], [OPTIMIZE] * count)
        self.assertEqual(following[count + 1 : count + 3], ["receiver", EXPLORE])

    def test_one_version_is_optimized_once_at_a_time(self):
        def script(req, work, cancel):
            if req.role == "worker" and req.round == 1:
                # Two tracks find the same version.
                return edit(req, work, "50\nthe same\n" if req.actor[0] == "1" else "90\n")
            if req.role == "worker":
                return reply(dict(summary="nothing", change="none"))
            return steps({}, req, work)

        self.execute(script, 4)
        one, two = self.starts("1.1", "1.2")
        self.assertEqual(one[3], "optimize 4")
        self.assertEqual(two[3:5], ["redirect 4", "explore 4"])

    def test_every_edited_file_is_scored_and_a_broken_round_ends_optimizing(self):
        for edited in (True, False):
            with self.subTest(edited=edited):
                self.path = self.path.with_name(f"edited-{edited}")

                def script(req, work, cancel):
                    if req.kind == OPTIMIZE and req.round == 4:
                        if edited:
                            (work / req.artifact).write_text("42\nbefore the crash\n")
                        return Reply(error="turn failed", fault="request", turns=[dict(input=9)])
                    return steps({}, req, work)

                report = self.execute(script, 5)
                row = next(row for row in report["trace"] if row["id"] == "1.1:4")
                self.assertEqual((row["kind"], row["score"]), (OPTIMIZE, 42 if edited else 50))
                following = "optimize 5" if edited else "redirect 5"
                self.assertEqual(self.starts("1.1")[0][4], following)
                if edited:
                    self.assertEqual(report["winner"]["summary"], "turn failed")
                    # The session of the crashed agent was saved too, and the next round goes on with it.
                    call = next(c for c in workspaces(Store(self.path)) if c["round"] == 5 and c["step"] == 1)
                    self.assertEqual(self.session(call["session"]), ["explore 1.1:1.1", "optimize 1.1:4.1"])


class Sessions(Case):
    def test_an_optimize_round_goes_on_with_a_copy_of_the_best_version_s_session(self):
        seen = {}

        def script(req, work, cancel):
            if req.role == "worker":
                seen[req.round, req.step] = (work.parent / "session" / "memory.txt").read_text().splitlines()
            return steps({"solo:2": 1, "solo:5": 1}, req, work)

        report = self.execute(script, 6, "solo")
        # Rounds 3 and 4 came after the best version, so its agent never heard of them.
        self.assertEqual(seen[4, 1], ["explore solo:4.1"])
        self.assertEqual(seen[4, 4], [f"explore solo:4.{s}" for s in range(1, 5)])
        self.assertEqual(seen[5, 1], ["explore solo:2.1", "optimize solo:5.1"])
        self.assertEqual(seen[5, 5], ["explore solo:2.1", *(f"optimize solo:5.{s}" for s in range(1, 6))])
        self.assertEqual(
            seen[6, 1],
            ["explore solo:2.1", *(f"optimize solo:5.{s}" for s in range(1, 6)), "optimize solo:6.1"],
        )
        step1 = {call["round"]: call for call in workspaces(Store(self.path)) if call["step"] == 1}
        for number, call in step1.items():
            optimizing = number > 4
            self.assertEqual(call["kind"], OPTIMIZE if optimizing else EXPLORE)
            self.assertEqual(bool(call["session"]), optimizing)
            self.assertIn(
                "Make one small change to improve your own version"
                if optimizing
                else "Build one idea that could",
                call["prompt"],
            )
        self.assertEqual((step1[5]["parent"], step1[6]["parent"]), ("solo:2", "solo:5"))
        self.assertEqual(step1[5]["files"]["solution.txt"], "49\nsolo:2\n")
        # The saved session did not change while a copy of it went on.
        self.assertEqual(self.session(step1[5]["session"]), ["explore solo:2.1"])
        self.assertEqual(report["winner"]["session"], step1[6]["session"])
        # Every version has its session, and the working copies are gone.
        self.assertEqual(list((self.path / "calls").iterdir()), [])

    def test_a_lost_session_stops_the_audit_and_the_round(self):
        self.execute({}, 3, "solo")
        store = Store(self.path)
        (store.blobs / store_session(store)).unlink()
        with self.assertRaises((ValueError, OSError)), rounds(4):
            Run.resume(self.path, provider=Scripted(), scorer=Lines()).execute()

    def test_the_default_plays_of_both_kinds(self):
        report = Run(self.path, offline("solo", tokens=8000), demo()).execute()
        self.assertEqual((report["stop"], report), ("tokens", audit(self.path)))
        self.assertEqual(set(self.kinds(report)), {EXPLORE, OPTIMIZE})
        stages = load(self.path)
        opt_rounds = [r for r in stages["worker_rounds"]["records"] if r["kind"] == OPTIMIZE]
        self.assertTrue(opt_rounds)
        # All completed optimize rounds before budget exhaustion ran all 5 steps.
        self.assertIn(5, {r["step_count"] for r in opt_rounds})


def store_session(store):
    """The saved session of the first scored version."""
    for op, row in store.read():
        if op == "reply" and (key := store.get(row["args"]["response"])["session"]):
            return key


class HalfWay(Case):
    """A stopped step goes on: in its own workspace, with its own memory, and as the same step."""

    ROUND = {EXPLORE: 1, OPTIMIZE: 4}

    def half(self, kind, stop):
        """A script whose target round does half of step 1 and then waits to be stopped."""
        tries = []

        def script(req, work, cancel):
            if req.kind != kind or req.round != self.ROUND[kind]:
                return steps({}, req, work)
            if req.step > 1:
                return edit(req, work, "99\nno-better\n")
            file = work / req.artifact
            tries.append(file.read_text())
            if len(tries) == 1:
                file.write_text("49\nhalf\n")
                stop()
                cancel.wait(20)
                return Reply(error="interrupted", turns=[dict(input=10)])
            return edit(req, work, file.read_text().replace("49\nhalf", "48\nwhole"))

        return script, tries

    def check(self, report, kind, tries):
        number = self.ROUND[kind]
        row = report["trace"][number - 1]
        self.assertEqual((row["id"], row["kind"], row["score"]), (f"solo:{number}", kind, 48))
        # The second try of step 1 found the edits of the first.
        self.assertEqual(tries[-1], "49\nhalf\n")
        made = next(r for r in workspaces(Store(self.path)) if r["round"] == number and r["step"] == 1)
        before = ["explore solo:1.1"] if kind == OPTIMIZE else []
        after = [f"{kind} solo:{number}.1"] * 2
        if kind == OPTIMIZE:
            self.assertEqual(self.session(made["session"]), before)
        answers = [
            Store(self.path).get(row["args"]["response"])
            for op, row in Store(self.path).read()
            if op == "reply" and row["args"]["call"] == made["call"]
        ]
        self.assertEqual(self.session(answers[-1]["session"]), before + after)
        self.assertEqual(report, audit(self.path))

    def test_pause_and_resume(self):
        for kind in (EXPLORE, OPTIMIZE):
            with self.subTest(kind):
                self.path = self.path.with_name(kind)
                script, tries = self.half(kind, lambda: pause(self.path))
                number = self.ROUND[kind]
                stopped = self.execute(script, number, "solo", grace=0)
                self.assertEqual((stopped["stop"], len(stopped["trace"])), ("paused", number - 1))
                self.assertEqual([(h["actor"], h["round"]) for h in stopped["held"]], [("solo", number)])
                with self.assertRaisesRegex(ValueError, "unconsumed assignment"):
                    fork(self.path, self.path.with_name(f"{kind}-fork"))
                report = self.execute(script, number, resume=True)
                self.assertEqual(len(tries), 2)
                self.check(report, kind, tries)

    def test_a_lost_connection_is_retried_in_the_same_round(self):
        for kind in (EXPLORE, OPTIMIZE):
            with self.subTest(kind):
                self.path = self.path.with_name(kind)
                script, tries = self.half(kind, lambda: None)

                def dropping(req, work, cancel):
                    cancel.set() if not tries else None
                    done = script(req, work, cancel)
                    if done and done.error:
                        done.error, done.fault = "connection lost", "transient"
                    return done

                report = self.execute(dropping, self.ROUND[kind], "solo")
                self.assertEqual((len(tries), report["held"]), (2, []))
                self.check(report, kind, tries)

    def test_a_run_that_was_killed(self):
        for kind in (EXPLORE, OPTIMIZE):
            with self.subTest(kind):
                self.path = self.path.with_name(kind)
                code = "import sys; from pathlib import Path; from tests.test_rounds import crash\n"
                code += "crash(Path(sys.argv[1]), sys.argv[2])"
                done = subprocess.run([sys.executable, "-c", code, self.path, kind], cwd=ROOT)
                self.assertEqual(done.returncode, 7)
                script, tries = self.half(kind, lambda: None)
                tries.append("the try of the killed run")
                report = self.execute(script, self.ROUND[kind], resume=True)
                self.check(report, kind, tries)


class HarnessSteps(Case):
    """The harness runs each round step-by-step: counting, scoring, keep/undo, reporting, pause/resume."""

    def test_ignoring_agent_gets_five_optimize_steps_and_at_most_four_explore_steps(self):
        counts = {}

        def script(req, work, cancel):
            if req.role != "worker":
                return None
            counts.setdefault((req.round, req.kind), []).append(req.step)
            file = work / req.artifact
            # Ignore the prompt and make six edits inside one call.
            for n in range(6):
                file.write_text(f"{90 - n}\nignored-edit-{req.round}-{req.step}-{n}\n")
            if req.round == 1:
                file.write_text("50\nexplore-win-step-1\n")
            elif req.round == 2:
                # Never beats 50 -> harness must stop after 1 build + 3 fixes = 4 steps.
                file.write_text(f"{60 + req.step}\nexplore-loss\n")
            elif req.round == 3:
                # Beats 50 on fix 2 (step 3) -> harness stops immediately at step 3.
                file.write_text("45\nexplore-win-fix-2\n" if req.step == 3 else "60\nnot-yet\n")
            elif req.round in (4, 5):
                # Never beats 45 -> stall_rounds=2 triggers optimize in round 6.
                file.write_text("60\nstall\n")
            elif req.round == 6:
                # Optimize round: even with 6 edits per call, harness runs exactly 5 steps.
                file.write_text(f"{45 - req.step}\nopt-step-{req.step}\n")
            return reply(dict(summary=f"did many edits in step {req.step}", change="six edits"))

        report = self.execute(script, 6, "solo")
        self.assertEqual(counts[1, EXPLORE], [1])
        self.assertEqual(counts[2, EXPLORE], [1, 2, 3, 4])
        self.assertEqual(counts[3, EXPLORE], [1, 2, 3])
        self.assertEqual(counts[4, EXPLORE], [1, 2, 3, 4])
        self.assertEqual(counts[5, EXPLORE], [1, 2, 3, 4])
        self.assertEqual(counts[6, OPTIMIZE], [1, 2, 3, 4, 5])
        self.assertEqual(report["winner"]["score"], 40)

    def test_optimize_undo_restores_exact_file(self):
        seen_on_disk = {}
        outside = self.path.parent / "outside.txt"
        outside.write_text("0\noutside\n")
        kept_v1 = "45\nexact-kept-v1\n  # keep trailing spaces   \n\n"
        kept_v2 = "40\nexact-kept-v2\n"

        def script(req, work, cancel):
            if req.role != "worker":
                return None
            if req.round == 1:
                return edit(req, work, "50\ninitial-best\n")
            if req.round in (2, 3):
                return edit(req, work, "60\nno-gain\n")
            if req.round == 4:
                file = work / req.artifact
                seen_on_disk[req.step] = file.read_text()
                if req.step == 1:
                    # Better -> kept.
                    return edit(req, work, kept_v1)
                if req.step == 2:
                    # Worse -> undone.
                    return edit(req, work, "70\nworse-change\n")
                if req.step == 3:
                    # Equal score (45) -> NOT better -> undone.
                    return edit(req, work, "45\nequal-must-undo\n")
                if req.step == 4:
                    # Broken (replace with symlink) -> undone and regular file restored.
                    file.unlink()
                    file.symlink_to(outside)
                    return reply(dict(summary="broke file", change="symlink"))
                if req.step == 5:
                    # Broken evaluation (non-numeric) -> undone, round result must be kept_v1.
                    return edit(req, work, "not-a-number\ncrash\n")
            if req.round == 5:
                file = work / req.artifact
                seen_on_disk[10 + req.step] = file.read_text()
                if req.step == 1:
                    # Delete file completely -> protocol_error -> undone on step 2.
                    file.unlink()
                    return reply(dict(summary="deleted", change="rm"))
                if req.step == 2:
                    return edit(req, work, kept_v2)
                return edit(req, work, "99\nworse\n")
            return None

        report = self.execute(script, 5, "solo", explore_fixes=0)
        # Step 1 started from 50; steps 2..5 all saw exact kept_v1 restored after worse/equal/symlink.
        self.assertEqual(seen_on_disk[1], "50\ninitial-best\n")
        self.assertEqual(seen_on_disk[2], kept_v1)
        self.assertEqual(seen_on_disk[3], kept_v1)
        self.assertEqual(seen_on_disk[4], kept_v1)
        self.assertEqual(seen_on_disk[5], kept_v1)
        # Round 4 ended with kept_v1; round 5 step 1 deleted it, step 2 saw exact kept_v1 restored.
        self.assertEqual(seen_on_disk[11], kept_v1)
        self.assertEqual(seen_on_disk[12], kept_v1)
        self.assertEqual(seen_on_disk[13], kept_v2)
        self.assertEqual(report["winner"]["artifact"], kept_v2)
        self.assertEqual(report["winner"]["score"], 40)

    def test_explore_no_undo_between_fixes_and_returns_best_of_round(self):
        seen_on_disk = {}

        def script(req, work, cancel):
            if req.role != "worker":
                return None
            file = work / req.artifact
            if req.round == 1:
                return edit(req, work, "50\nbase\n")
            if req.round == 2:
                seen_on_disk[req.step] = file.read_text()
                # Never beats 50; best of round is step 2 (score 55).
                outputs = {
                    1: "70\nidea-v1\n",
                    2: "55\nidea-v2-best\n",
                    3: "broken\ncrash-v3\n",
                    4: "65\nidea-v4\n",
                }
                return edit(req, work, outputs[req.step])
            return None

        report = self.execute(script, 2, "solo")
        # Explore never undoes between fixes: each fix sees the file from the previous step.
        self.assertEqual(seen_on_disk[1], "50\nbase\n")
        self.assertEqual(seen_on_disk[2], "70\nidea-v1\n")
        self.assertEqual(seen_on_disk[3], "55\nidea-v2-best\n")
        self.assertEqual(seen_on_disk[4], "broken\ncrash-v3\n")
        row = report["trace"][1]
        self.assertEqual((row["id"], row["score"], row["status"]), ("solo:2", 55, "ok"))

    def test_each_new_message_starts_with_last_step_result_within_and_across_rounds(self):
        prompts = {}

        def script(req, work, cancel):
            if req.role != "worker":
                return None
            prompts[req.round, req.step] = req.prompt
            if req.round == 1:
                return edit(req, work, "50\nwin\n")
            if req.round == 2:
                # Step 1 scores 70 (kept), step 2 crashes (kept), step 3 scores 60 (kept), step 4 scores 65.
                out = {1: "70\nv1\n", 2: "bad\n", 3: "60\nv3\n", 4: "65\nv4\n"}[req.step]
                return edit(req, work, out)
            if req.round == 3:
                return edit(req, work, "70\nstall\n")
            if req.round == 4:
                # Optimize round on solo:1 (session from round 1).
                # Step 1 improves (45, kept), step 2 regresses (60, undone),
                # step 3 crashes (undone), step 4 improves (40, kept), step 5 regresses (49, undone).
                out = {1: "45\ns1\n", 2: "60\ns2\n", 3: "bad\n", 4: "40\ns4\n", 5: "49\ns5\n"}[req.step]
                return edit(req, work, out)
            if req.round == 5:
                # Second optimize round on solo:4 (session from round 4) -> starts with round 4 step 5 result!
                return edit(req, work, "55\nno-gain\n")
            return None

        self.execute(script, 5, "solo")
        # Within explore round 2:
        self.assertTrue(prompts[2, 2].startswith("Last step result: score 70.0; kept.\n\n"))
        self.assertTrue(prompts[2, 3].startswith("Last step result: error: wrong_answer; kept.\n\n"))
        # Across rounds (explore round 1 -> optimize round 4):
        self.assertTrue(prompts[4, 1].startswith("Last step result: score 50.0; kept.\n\n"))
        # Within optimize round 4:
        self.assertTrue(prompts[4, 2].startswith("Last step result: score 45.0; kept.\n\n"))
        self.assertTrue(
            prompts[4, 3].startswith(
                "Last step result: score 60.0; undone. `solution.txt` has been restored to the last kept version (score 45.0).\n\n"
            )
        )
        self.assertTrue(
            prompts[4, 4].startswith(
                "Last step result: error: wrong_answer; undone. `solution.txt` has been restored to the last kept version (score 45.0).\n\n"
            )
        )
        self.assertTrue(prompts[4, 5].startswith("Last step result: score 40.0; kept.\n\n"))
        # Across rounds (optimize round 4 step 5 undone -> optimize round 5 step 1):
        self.assertTrue(
            prompts[5, 1].startswith(
                "Last step result: score 49.0; undone. `solution.txt` has been restored to the last kept version (score 40.0).\n\n"
            )
        )

    def test_pause_and_resume_between_steps_in_middle_of_round(self):
        for kind, target_round in ((EXPLORE, 2), (OPTIMIZE, 4)):
            with self.subTest(kind=kind):
                self.path = self.path.with_name(f"between-{kind}")
                steps_seen = []

                def script(req, work, cancel):
                    if req.role != "worker":
                        return None
                    if req.round == target_round:
                        steps_seen.append((req.step, (work / req.artifact).read_text()))
                        if kind == EXPLORE:
                            return edit(req, work, {1: "70\ne1\n", 2: "60\ne2\n", 3: "45\ne3\n"}[req.step])
                        return edit(
                            req,
                            work,
                            {1: "45\no1\n", 2: "60\no2\n", 3: "42\no3\n", 4: "55\no4\n", 5: "40\no5\n"}[
                                req.step
                            ],
                        )
                    if req.round == 1:
                        return edit(req, work, "50\nr1\n")
                    return edit(req, work, "70\nweak\n")

                def pause_after_step_2(state):
                    open_round = state.open_rounds.get("solo")
                    return (
                        open_round is not None
                        and open_round.round == target_round
                        and open_round.step == 2
                        and not open_round.in_flight
                    )

                cfg = offline("solo", speculative_grace=0, tokens=1_000_000)
                with rounds(target_round):
                    paused = Run(
                        self.path,
                        cfg,
                        task(),
                        Scripted(script=script),
                        scorer=Lines(),
                        pause_when=pause_after_step_2,
                    ).execute()
                self.assertEqual((paused["stop"], paused["held"]), ("paused", []))
                self.assertEqual(len(paused["trace"]), target_round - 1)
                self.assertEqual([step for step, _ in steps_seen], [1, 2])
                self.assertEqual(paused, audit(self.path))
                # Cannot fork mid-round.
                with self.assertRaisesRegex(ValueError, "unconsumed assignment"):
                    fork(self.path, self.path.with_name(f"fork-{kind}"))
                # Resume continues directly at step 3 in the same workspace and session.
                with rounds(target_round):
                    resumed = Run.resume(
                        self.path, provider=Scripted(script=script), scorer=Lines()
                    ).execute()
                self.assertEqual(resumed, audit(self.path))
                if kind == EXPLORE:
                    self.assertEqual([step for step, _ in steps_seen], [1, 2, 3])
                    self.assertEqual(steps_seen[2][1], "60\ne2\n")
                    self.assertEqual(resumed["winner"]["score"], 45)
                else:
                    self.assertEqual([step for step, _ in steps_seen], [1, 2, 3, 4, 5])
                    # Step 2 (60) was undone, so step 3 after resume saw step 1's kept file (45).
                    self.assertEqual(steps_seen[2][1], "45\no1\n")
                    self.assertEqual(resumed["winner"]["score"], 40)

    def test_mid_round_crash_with_edit_and_rejected_call_switching(self):
        steps_seen = []

        def script(req, work, cancel):
            if req.role != "worker":
                return None
            if req.round == 1:
                return edit(req, work, "50\nr1\n")
            if req.round in (2, 3):
                return edit(req, work, "70\nweak\n")
            if req.round == 4:
                # Optimize round 4: step 1 improves (45), step 2 crashes after editing (42, scored!),
                # step 3 is rejected -> ends round 4 with kept 42 (local gain -> round 5 is optimize!).
                steps_seen.append((req.round, req.step))
                if req.step == 1:
                    return edit(req, work, "45\ns1\n")
                if req.step == 2:
                    (work / req.artifact).write_text("42\ncrashed-with-edit\n")
                    return Reply(error="agent crashed", fault="output", turns=[dict(input=10, output=5)])
                if req.step == 3:
                    return Reply(error="rejected", fault="request", refused=True, duration=0.01)
            if req.round == 5:
                # Optimize round 5: step 1 regresses (60, undone), step 2 rejected -> ends with kept 42
                # (no local gain -> switches back to explore in round 6!).
                steps_seen.append((req.round, req.step))
                if req.step == 1:
                    return edit(req, work, "60\nworse\n")
                return Reply(error="rejected", fault="request", refused=True, duration=0.01)
            if req.round == 6:
                steps_seen.append((req.round, req.step))
                return edit(req, work, "30\nexplored-again\n")
            return None

        report = self.execute(script, 6, "solo", explore_fixes=0)
        self.assertEqual(steps_seen, [(4, 1), (4, 2), (4, 3), (5, 1), (5, 2), (6, 1)])
        self.assertEqual(
            [(row["id"], row["kind"], row["score"]) for row in report["trace"][3:]],
            [("solo:4", OPTIMIZE, 42), ("solo:5", OPTIMIZE, 42), ("solo:6", EXPLORE, 30)],
        )

    def test_prismtrace_shows_each_step_number_score_and_kept_or_undone(self):
        def script(req, work, cancel):
            if req.role != "worker":
                return None
            if req.round == 1:
                return edit(req, work, "50\nr1\n")
            if req.round in (2, 3):
                return edit(req, work, "70\nweak\n")
            if req.round == 4:
                out = {1: "45\ns1\n", 2: "60\ns2\n", 3: "40\ns3\n", 4: "40\ns4\n", 5: "bad\n"}[req.step]
                return edit(req, work, out)
            return None

        self.execute(script, 4, "solo", explore_fixes=1)
        write(self.path)
        stages = load(self.path)
        opt_round = stages["worker_rounds"]["records"][3]
        self.assertEqual(opt_round["step_count"], 5)
        self.assertEqual(
            [(s["step"], s["score"], s["kept"], s["decision"]) for s in opt_round["steps"]],
            [
                (1, 45.0, True, "kept"),
                (2, 60.0, False, "undone"),
                (3, 40.0, True, "kept"),
                (4, 40.0, False, "undone"),
                (5, None, False, "undone"),
            ],
        )
        opt_behav = [r for r in stages["worker_behaviour"]["records"] if r["round"] == 4]
        self.assertEqual(
            [(r["step"], r["score"], r["decision"]) for r in opt_behav],
            [
                (1, 45.0, "kept"),
                (2, 60.0, "undone"),
                (3, 40.0, "kept"),
                (4, 40.0, "undone"),
                (5, None, "undone"),
            ],
        )
        summary = summarize(self.path)
        text = format_summary(summary)
        self.assertIn("Steps:", text)
        self.assertIn("solo:r4 (optimize): #1 score=45.0 kept, #2 score=60.0 undone", text)
        self.assertIn("#5 status=wrong_answer undone", text)

    def test_config_settings_and_no_cli_options(self):
        cfg = offline()
        self.assertEqual((cfg.optimize_steps, cfg.explore_fixes), (5, 3))
        with self.assertRaises(ValueError):
            offline(optimize_steps=0)
        with self.assertRaises(ValueError):
            offline(explore_fixes=-1)
        for flag in ("--optimize-steps", "--explore-fixes"):
            proc = subprocess.run(
                [sys.executable, "-m", "prismcore", "run", str(self.path), flag, "2"],
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 2)


ROOT = Path(__file__).resolve().parents[1]


class Outline(unittest.TestCase):
    def test_python_and_braces(self):
        filler = "# padding\n" * 300
        code = "class A:\n    def b(self):\n        def c():\n            pass\n\n\ndef d():\n    pass\n"
        cpp = "#include <x>\nint solve(int n) {\n  if (n) {\n  }\n}\nstruct P {\n  int x;\n};\n"
        text = outline({"a.py": code + filler, "copy.py": code + filler, "b.cpp": cpp + "// x\n" * 500})
        for line in ("  - 1-4 class A", "    - 2-4 def b", "      - 3-4 def c", "  - 7-8 def d"):
            self.assertIn(line + "\n", text)
        self.assertIn("  - 2-5 int solve(int n)\n  - 6-8 struct P", text)
        self.assertIn("- `copy.py`: the same text as `a.py`", text)

    def test_what_cannot_be_described_is_only_measured(self):
        text = outline({"short.py": "def f(): pass\n", "bad.py": "def (\n" * 500, "data.csv": "1,2\n" * 900})
        self.assertIn("- `short.py`: 1 lines, 14 characters\n- `bad.py`", text)
        self.assertIn("It does not parse", text)
        self.assertTrue(text.endswith("- `data.csv`: 900 lines, 3600 characters"))


if __name__ == "__main__":
    unittest.main()
