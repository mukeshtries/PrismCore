"""The receiver's rules: first-time offers only, a limit on each family, and evidence of earlier combines."""

import re
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from prismcore.orchestration.search import family
from prismcore.providers.base import Reply
from prismcore.providers.scripted import Scripted
from prismcore.runtime import state as machine
from prismcore.runtime.engine import Run, audit, pause, replay
from prismcore.workers.protocol import CHOICES, schema
from prismtrace.serialization import parse
from prismtrace.stages import summarize, write
from prismtrace.storage import Store
from tests.support import decisions, edit, offline, records, reply, workspaces
from tests.test_trace import load
from tests.test_workspace import Lines, task

# The scores of the four tracks before the first exchange of an earlier kernel run. With nothing to limit
# them, all four tracks continued from the kernel of 2.2 two rounds later.
KERNEL = {"1.1": 1041, "1.2": 1050, "2.1": 1092, "2.2": 993}


class Exchanges(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve() / "run"

    def run_tracks(self, script, metric="min", initial="2000", **settings):
        settings = dict(k=2, depth=2, rounds=5, schedule="rounds", levels={1: [1, 3], 2: [2, 4]}) | settings
        job = task()
        job = type(job)(job.public, initial + "\n", metric, [0], artifact=job.artifact)
        report = Run(self.path, offline(**settings), job, Scripted(script=script), scorer=Lines()).execute()
        self.assertEqual(report, audit(self.path))
        return report

    @staticmethod
    def eager(sign=1):
        """Every receiver combines the strongest offer, and every round gains a little."""

        def script(req, work, cancel):
            if req.role == "receiver":
                offers = records(work)
                top = min(offers, key=lambda slot: (sign * offers[slot]["score"], slot))
                return reply(decisions(dict.fromkeys(offers, "ignore") | {top: "combine"}))
            if req.role == "worker":
                value = sign * KERNEL[req.actor]
                if req.round > 1:
                    value = float((work / req.artifact).read_text().splitlines()[0]) - sign * 2
                return edit(req, work, f"{value}\n{req.actor}:{req.round}\n")

        return script

    def test_at_most_half_the_tracks_share_a_family(self):
        seen = []
        room = machine.State.room

        def watched(state, track, offer):
            answer = room(state, track, offer)
            seen.append(Counter(line for t in state.tracks.values() for line in state.families(t)))
            return answer

        machine.State.room = watched
        self.addCleanup(setattr, machine.State, "room", room)
        base = self.path

        def stuck(sign):
            """Only 2.2 goes on gaining, so every other track keeps looking at its ideas."""
            eager = self.eager(sign)

            def script(req, work, cancel):
                if req.role == "worker" and req.round > 1 and req.actor != "2.2":
                    value = (work / req.artifact).read_text().splitlines()[0]
                    return edit(req, work, f"{value}\n{req.actor}:{req.round}\n")
                return eager(req, work, cancel)

            return script

        progress = dict(schedule="progress", levels={}, max_redirects=0, rounds=6, combine_grace=0)
        for method, script, settings in (
            ("polyphonic", self.eager, {}),
            ("adaptive", stuck, dict(progress, speculative_grace=0)),
        ):
            for metric, sign, initial in (("min", 1, "2000"), ("max", -1, "-2000")):
                for ordered in (True, False):
                    with self.subTest(method=method, metric=metric, ordered=ordered):
                        self.path = base.with_name(f"{method}-{metric}-{ordered}")
                        report = self.run_tracks(
                            script(sign), metric, initial, method=method, ordered=ordered, **settings
                        )
                        state = replay(Store(self.path))
                        lines = Counter(family(state.candidates, t.best) for t in state.tracks.values())
                        self.assertLessEqual(max(lines.values()), 2, lines)
                        # The limit was needed, and the strongest family did spread up to it.
                        self.assertTrue(any(row["limited"] for row in report["decisions"]))
                        self.assertEqual(lines["2.2:1"], 2)
        self.assertLessEqual(max(max(row.values(), default=0) for row in seen), 2)

    def test_the_receiver_knows_where_a_combination_starts(self):
        self.run_tracks(self.eager())
        store = Store(self.path)
        workers = {(call["actor"], call["round"]): call for call in workspaces(store)}
        owners = set()
        for call in workspaces(store, "receiver"):
            shown = re.search(r"^Starting candidate if combined: (.*)$", call["prompt"], re.M)[1]
            starts = dict(part.split(" ") for part in shown.split(", "))
            scores = {
                path.split("/")[1]: parse(text)["score"]
                for path, text in call["files"].items()
                if re.fullmatch(r"offers/[^/]+/record.json", path)
            }
            self.assertEqual(set(starts), set(scores))
            taken = starts[min(scores, key=lambda slot: (scores[slot], slot))]
            other = parse(workers[call["actor"], call["round"]]["files"]["reference/record.json"])["owner"]
            self.assertEqual({taken, other}, {"OURS", "OFFER"})
            owners.add(taken)
        self.assertEqual(owners, {"OURS", "OFFER"})

    def test_a_repeated_offer_costs_no_call(self):
        calls = []

        def script(req, work, cancel):
            if req.role == "receiver":
                calls.append((req.actor, req.round))
                return reply(decisions(dict.fromkeys(records(work), "ignore")))
            if req.role == "worker":
                # Nobody improves after the first round, so every later offer is a repeat.
                return edit(req, work, f"{KERNEL[req.actor] + req.round}\n{req.actor}\n")

        report = self.run_tracks(script, levels={1: [1, 2, 3, 4], 2: []})
        self.assertEqual(sorted(calls), [(track, 2) for track in sorted(KERNEL)])
        self.assertEqual((report["offer_slots"], report["repeated_offers"]), (4, 12))
        write(self.path)
        stages = load(self.path)["exchanges"]
        self.assertEqual((len(stages["records"]), stages["dropped"], stages["unserved"]), (4, 12, []))
        self.assertEqual(summarize(self.path)["exchanges"]["dropped_offers"], 12)

    def test_a_repeat_in_a_waiting_batch_is_dropped_too(self):
        calls = []

        def script(req, work, cancel):
            if req.role == "receiver":
                calls.append((req.actor, sorted(records(work))))
                return reply(decisions(dict.fromkeys(records(work), "ignore")), 1)
            if req.role == "worker":
                # One charge crosses 10, 20, 25, 30 and 40 percent at once.
                big = (req.actor, req.round) == ("2.2", 2)
                value = KERNEL[req.actor] - req.round
                return edit(req, work, f"{value}\n{req.actor}:{req.round}\n", tokens=4200 if big else 1)
            return reply(Scripted.split(req.prompt), 1)

        report = self.run_tracks(script, schedule="tokens", levels={}, rounds=8)
        self.assertEqual(report["milestones"], [10, 20, 25, 30, 40])
        # The batch of 25 percent keeps only its offer from the other group.
        self.assertEqual(Counter(actor for actor, _ in calls), dict.fromkeys(KERNEL, 2))
        self.assertTrue(all(len(slots) == 1 for _, slots in calls))
        write(self.path)
        stages = load(self.path)["exchanges"]
        self.assertEqual(stages["dropped"], report["repeated_offers"])
        self.assertEqual(len(stages["records"]), report["offer_slots"])
        self.assertNotIn(None, [row["action"] for row in stages["records"]])

    def test_a_receiver_cannot_adopt(self):
        self.assertEqual(CHOICES, ("ignore", "combine"))
        choices = schema("receiver")["properties"]["decisions"]["items"]["properties"]["action"]["enum"]
        self.assertEqual(choices, ["ignore", "combine"])

        def script(req, work, cancel):
            if req.role == "receiver":
                self.assertNotIn("adopt", req.prompt)
                return reply(decisions(dict.fromkeys(records(work), "adopt")))
            return self.eager()(req, work, cancel)

        report = self.run_tracks(script, rounds=2, levels={1: [1], 2: []})
        self.assertEqual({row["status"] for row in report["decisions"]}, {"protocol_error"})
        self.assertTrue(all("no valid action" in row["reason"] for row in report["decisions"]))
        parents = {row["id"]: row["parent"] for row in report["trace"]}
        self.assertEqual({t: parents[f"{t}:2"] for t in KERNEL}, {t: f"{t}:1" for t in KERNEL})

    def test_the_receiver_reads_what_earlier_combines_gained(self):
        self.run_tracks(self.eager())
        calls = {(c["actor"], c["round"]): c for c in workspaces(Store(self.path), "receiver")}
        self.assertEqual(calls["1.1", 2]["files"]["context/combined.jsonl"], "")
        rows = [parse(line) for line in calls["1.1", 4]["files"]["context/combined.jsonl"].splitlines()]
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(set(row), {"note", "start_score", "score", "status", "improved"})
            self.assertEqual((row["note"], row["improved"]), ("use the other approach", True))
            self.assertEqual(row["start_score"] - row["score"], 2)
        for prompt in (call["prompt"] for call in calls.values()):
            self.assertIn("Answer three questions for each offer", prompt)
            self.assertIn("Neither action is the normal one", prompt)
            self.assertNotRegex(prompt, r"\{\w*\}")

    def test_a_paused_run_decides_the_same(self):
        whole = self.run_tracks(self.eager())
        self.path = self.path.with_name("paused")

        def pausing(req, work, cancel):
            if req.role == "receiver" and req.round == 3:
                pause(self.path)
            return self.eager()(req, work, cancel)

        stopped = self.run_tracks(pausing)
        self.assertEqual(stopped["stop"], "paused")
        job = replay(Store(self.path)).task
        done = Run.resume(
            self.path, task=job, provider=Scripted(script=self.eager()), scorer=Lines()
        ).execute()
        self.assertEqual(done, audit(self.path))
        for name in ("winner", "decisions"):
            self.assertEqual(done[name], whole[name])

    def test_a_redirect_offers_only_families_with_room(self):
        shown = []

        def script(req, work, cancel):
            if req.role == "redirect":
                shown.append(req)
                way = dict(representation="new", construction=f"{req.round}", improvement="new")
                return Reply(dict(diagnosis="stalled", direction=way, seed="self"), [dict(input=9, output=9)])
            if req.role == "worker":
                value = 1000 if req.actor == "1" else 900 - req.round
                return edit(req, work, f"{value}\n{req.actor}:{req.round}\n")

        self.run_tracks(
            script,
            k=2,
            depth=1,
            method="adaptive",
            schedule="off",
            levels={},
            stall_rounds=1,
            max_redirects=1,
        )
        # Of two tracks, each keeps its own family.
        self.assertEqual(len(shown), 1)
        self.assertFalse([path for path in shown[0].files if path.startswith("frontier/")])
        self.assertIn('none (use "self")', shown[0].prompt)


if __name__ == "__main__":
    unittest.main()
