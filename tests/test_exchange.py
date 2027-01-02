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
from prismcore.workers.protocol import ACTIONS, schema
from prismtrace.serialization import parse
from prismtrace.storage import Store
from tests.support import decisions, edit, offline, records, reply, rounds, workspaces
from tests.test_workspace import Lines, task

# The scores of the four tracks before the first exchange of an earlier kernel run. With nothing to limit
# them, all four tracks continued from the kernel of 2.2 two rounds later.
KERNEL = {"1.1": 1041, "1.2": 1050, "2.1": 1092, "2.2": 993}


class Exchanges(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve() / "run"

    def run_tracks(self, script, metric="min", initial="2000", number=6, **settings):
        """Four tracks that never stall, unless a test says otherwise."""
        base = dict(k=2, depth=2, tokens=1_000_000, stall_rounds=99, combine_grace=0, speculative_grace=0)
        job = task()
        job = type(job)(job.public, initial + "\n", metric, [0], artifact=job.artifact)
        with rounds(number):
            report = Run(
                self.path, offline(**(base | settings)), job, Scripted(script=script), scorer=Lines()
            ).execute()
        self.assertEqual(report, audit(self.path))
        return report

    @staticmethod
    def eager(sign=1):
        """Only 2.2 goes on gaining, so every other track looks at its ideas and combines the strongest."""

        def script(req, work, cancel):
            if req.role == "receiver":
                offers = records(work)
                top = min(offers, key=lambda slot: (sign * offers[slot]["score"], slot))
                return reply(decisions(dict.fromkeys(offers, "ignore") | {top: "combine"}))
            if req.role == "worker":
                value = sign * KERNEL[req.actor]
                if req.round > 1:
                    gain = sign * 2 if req.actor == "2.2" else 0
                    value = float((work / req.artifact).read_text().splitlines()[0]) - gain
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

        for metric, sign, initial in (("min", 1, "2000"), ("max", -1, "-2000")):
            for ordered in (True, False):
                with self.subTest(metric=metric, ordered=ordered):
                    self.path = base.with_name(f"{metric}-{ordered}")
                    report = self.run_tracks(self.eager(sign), metric, initial, ordered=ordered)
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
        workers = {(call["actor"], call["round"]): call for call in workspaces(store) if call["step"] == 1}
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

    def test_an_offer_in_a_waiting_batch_is_dropped_once_the_track_has_it(self):
        self.run_tracks(self.eager(), number=3)
        state = replay(Store(self.path))
        track, other = state.tracks["1.1"], state.tracks["2.1"]
        offers = {name: state.tracks[name].history[-1] for name in ("1.2", "2.1", "2.2")}
        track.queue = [("a", {"1.2": offers["1.2"], "2.1": offers["2.1"]}), ("b", {"2.1": offers["2.1"]})]
        # It decided on one of them, and then another one in the next batch was decided too.
        self.assertEqual(state.judge(track, {"2.1": offers["2.1"]}), [["a", "2.1"], ["b", "2.1"]])
        self.assertEqual(track.queue, [("a", {"1.2": offers["1.2"]})])
        self.assertEqual(state.report()["repeated_offers"], 2)
        self.assertNotIn(offers["2.1"].artifact, other.judged)

    def test_a_receiver_cannot_adopt(self):
        self.assertEqual(ACTIONS, ("ignore", "combine"))
        choices = schema("receiver")["properties"]["decisions"]["items"]["properties"]["action"]["enum"]
        self.assertEqual(choices, ["ignore", "combine"])

        def script(req, work, cancel):
            if req.role == "receiver":
                self.assertNotIn("adopt", req.prompt)
                return reply(decisions(dict.fromkeys(records(work), "adopt")))
            return self.eager()(req, work, cancel)

        report = self.run_tracks(script, number=4)
        self.assertEqual({row["status"] for row in report["decisions"]}, {"protocol_error"})
        self.assertTrue(all("no valid action" in row["reason"] for row in report["decisions"]))
        self.assertFalse([row["id"] for row in report["trace"] if row["reference"]])

    def test_the_receiver_reads_what_earlier_combines_gained(self):
        self.run_tracks(self.eager(), number=7)
        calls = [c for c in workspaces(Store(self.path), "receiver") if c["actor"] == "1.1"]
        self.assertEqual(calls[0]["files"]["context/combined.jsonl"], "")
        rows = [parse(line) for line in calls[-1]["files"]["context/combined.jsonl"].splitlines()]
        self.assertEqual(len(rows), len(calls) - 1)
        self.assertGreater(len(rows), 1)
        for row in rows:
            self.assertEqual(set(row), {"note", "start_score", "score", "status", "improved"})
            self.assertEqual((row["note"], row["improved"]), ("use the other approach", False))
            self.assertEqual(row["start_score"], row["score"])
        for prompt in (call["prompt"] for call in calls):
            self.assertIn("How you weigh the offers is your judgment.", prompt)
            self.assertNotRegex(prompt, r"\{\w*\}")

    def test_a_paused_run_decides_the_same(self):
        # One call at a time in turns, so an interrupted call cannot change the order of the others.
        single = dict(parallel=1, explore_weight=100)
        whole = self.run_tracks(self.eager(), **single)
        self.path = self.path.with_name("paused")

        def pausing(req, work, cancel):
            if req.role == "receiver" and req.round == 4:
                pause(self.path)
            return self.eager()(req, work, cancel)

        stopped = self.run_tracks(pausing, **single)
        self.assertEqual(stopped["stop"], "paused")
        self.assertLess(len(stopped["trace"]), len(whole["trace"]))
        with rounds(6):
            done = Run.resume(self.path, provider=Scripted(script=self.eager()), scorer=Lines()).execute()
        self.assertEqual(done, audit(self.path))
        self.assertEqual(done["decisions"], whole["decisions"])
        for row in (done["winner"], whole["winner"]):
            self.assertEqual(row.pop("ancestry")["initial"]["score"], 2000)
        self.assertEqual(done["winner"], whole["winner"])

    def test_a_redirect_offers_only_families_with_room(self):
        shown = []

        def script(req, work, cancel):
            if req.role == "redirect":
                shown.append(req)
                way = dict(representation="new", construction=f"{req.round}", improvement="new")
                return Reply(dict(diagnosis="stalled", direction=way, seed="self"), [dict(input=9, output=9)])
            if req.role == "receiver":
                return reply(decisions(dict.fromkeys(records(work), "ignore")))
            if req.role == "worker":
                value = 1000 if req.actor == "1" else 900 - req.round
                return edit(req, work, f"{value}\n{req.actor}:{req.round}\n")

        self.run_tracks(script, number=5, k=2, depth=1, stall_rounds=1)
        # Of two tracks, each keeps its own family.
        self.assertTrue(shown)
        self.assertFalse([path for path in shown[0].files if path.startswith("frontier/")])
        self.assertIn('none (use "self")', shown[0].prompt)


if __name__ == "__main__":
    unittest.main()
