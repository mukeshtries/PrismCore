"""The measure of a round, and what follows from it: exchanges, shared ideas and new directions."""

import tempfile
import unittest
from pathlib import Path

from prismcore.orchestration.adaptive import AdaptivePolicy, unified_diff_text
from prismcore.orchestration.planning import preview
from prismcore.orchestration.search import Track, better, gained
from prismcore.providers.base import Reply
from prismcore.providers.scripted import Scripted
from prismcore.runtime.engine import Run, audit, fork, pause, replay
from prismcore.workers.protocol import validate_redirect
from prismtrace.serialization import parse
from prismtrace.stages import format_summary, summarize, write
from prismtrace.storage import Store
from tests.support import decisions, edit, offline, records, reply, workspaces
from tests.test_adaptive import make_candidate
from tests.test_trace import load
from tests.test_workspace import Lines, task

# Every scored round of two real runs, in the order they were scored: the round, the candidate it started
# from, its reference, its score and the tokens of its track since the round before.
SOL = (
    ("2.1:1", "initial", None, 1119, 1098785),
    ("2.2:1", "initial", None, 1073, 1723144),
    ("1.1:1", "initial", None, 1071, 3386435),
    ("2.1:2", "2.1:1", None, 1092, 2289084),
    ("1.2:1", "initial", None, 1115, 4579569),
    ("1.1:2", "1.1:1", None, 1041, 868091),
    ("1.2:2", "1.2:1", None, 1050, 1444043),
    ("2.2:2", "2.2:1", None, 993, 4730825),
    ("2.1:3", "1.1:2", "2.1:2", 1021, 1161324),
    ("1.1:3", "2.2:2", "1.1:2", 982, 1331642),
    ("2.2:3", "2.2:2", "1.1:2", 970, 4205146),
    ("1.2:3", "2.2:2", "1.2:2", 986, 6166484),
    ("1.1:4", "1.1:3", "1.2:3", 965, 1615609),
    ("2.2:4", "2.2:3", "2.1:3", 967, 1956943),
    ("1.2:4", "1.1:3", "1.2:3", 980, 4599929),
    ("2.1:4", "2.2:3", "2.1:3", 970, 5048640),
    ("2.2:5", "1.1:4", "2.2:4", 962, 1899928),
    ("1.1:5", "1.1:4", "2.2:4", 964, 1930060),
    ("2.1:5", "1.1:4", "2.1:4", 964, 2075428),
    ("1.2:5", "2.2:4", "1.2:4", 975, 3460829),
)
GROK = (
    ("1.1:1", "initial", None, 2103, 1940406),
    ("1.2:1", "initial", None, 2103, 4666774),
    ("1.1:2", "1.1:1", None, 2092, 1571238),
    ("2.1:1", "initial", None, 1674, 5625082),
    ("1.2:2", "1.2:1", None, 2085, 2279970),
    ("2.2:1", "initial", None, 1789, 15899125),
    ("2.1:2", "2.1:1", None, 1452, 5387955),
    ("2.2:2", "2.2:1", None, 1709, 10767990),
    ("1.2:3", "1.2:2", None, 2080, 1124480),
    ("2.2:3", "2.2:2", None, 1438, 10624615),
    ("1.1:3", "2.1:2", None, 1451, 9387154),
    ("2.1:3", "2.1:2", None, 1410, 1803541),
)
TRACKS = "1.1", "1.2", "2.1", "2.2"
WAY = dict(representation="a new way", construction="c", improvement="i")


def settings(**changes):
    """Four tracks that commit in dispatch order, without grace branches unless a test asks for them."""
    base = dict(method="adaptive", k=2, depth=2, rounds=5, schedule="progress", tokens=1_000_000)
    return offline(**(base | dict(speculative_grace=0, combine_grace=0) | changes))


def exchanges(row):
    """The exchanges that one event of the log brought."""
    effect = row.get("effect") or {}
    stop = effect.get("stop")
    return (effect.get("triggered") or []) + (stop["triggered"] if isinstance(stop, dict) else [])


class Measure(unittest.TestCase):
    def follow(self, rows, factor=4, metric="min", scale=1):
        """Pass recorded rounds to the policy. Returns the weak and big ones and when a track stalls."""
        policy = AdaptivePolicy(settings(worth=factor), metric)
        sign = scale if metric == "min" else -scale
        initial = make_candidate("initial", 147734 * sign, author="initial")
        known, leader = {"initial": initial}, initial
        tracks = {name: Track(name, {}, initial) for name in TRACKS}
        found, stalls, local = {}, [], {}
        for cid, start, other, score, cost in rows:
            track, parent = tracks[cid.split(":")[0]], known[start]
            base = track.best if better(metric, track.best.score, parent.score) else parent
            row = make_candidate(cid, score * sign, author=track.name, parent=start, ref=other)
            row = type(row)(**vars(row) | dict(start=base.id, gain=gained(metric, score * sign, base.score)))
            known[cid] = row
            local[cid], leads = track.record(row, metric), better(metric, row.score, leader.score)
            leader = row if leads else leader
            found[cid] = policy.record_attempt(
                track, row, parent, other and known[other], base, cost, local[cid], leads
            )
            if policy.stalled(track):
                stalls.append(cid)
        picked = {kind: [c for c, k in found.items() if k == kind] for kind in ("weak", "breakthrough")}
        return picked, stalls, local, known, policy

    def test_two_recorded_runs(self):
        weak = ["1.2:3", "2.2:4", "1.2:4", "2.1:4", "2.2:5", "1.1:5", "2.1:5", "1.2:5"]
        for metric, scale in (("min", 1), ("max", 1), ("min", 1000), ("max", 0.001)):
            with self.subTest(metric=metric, scale=scale):
                picked, stalls, local, known, policy = self.follow(SOL, metric=metric, scale=scale)
                self.assertEqual(picked, dict(weak=weak, breakthrough=[]))
                self.assertEqual(stalls, ["1.2:4", "2.2:5", "2.1:5", "1.2:5"])
                # This round beat its track's old best and was still worse than what it started from.
                self.assertTrue(local["1.2:5"])
                self.assertAlmostEqual(known["1.2:5"].gain, -8 * scale)
                # Combinations bring no idea of their own, unless they are a breakthrough.
                self.assertEqual(
                    [idea.candidate.id for idea in policy.ideas], ["2.1:2", "1.1:2", "1.2:2", "2.2:2"]
                )
                picked, stalls, *_ = self.follow(GROK, metric=metric, scale=scale)
                self.assertEqual(picked, dict(weak=["1.1:3"], breakthrough=["2.2:3"]))
                self.assertEqual(stalls, [])

    def test_the_factor_is_not_delicate(self):
        for rows in (SOL, GROK):
            self.assertEqual(self.follow(rows, 4)[:2], self.follow(rows, 6)[:2])
        for factor in (3, 10):
            self.assertEqual(self.follow(GROK, factor)[:2], self.follow(GROK, 4)[:2])
            weak = set(self.follow(SOL, factor)[0]["weak"])
            self.assertLessEqual({"1.2:3", "1.2:4", "2.1:4", "1.1:5", "2.1:5", "1.2:5"}, weak)
            self.assertFalse({"2.1:2", "1.1:2", "1.2:2", "2.2:2"} & weak)

    def test_a_round_the_provider_broke_is_not_measured(self):
        policy = AdaptivePolicy(settings(), "min")
        start = make_candidate("initial", 100)
        track = Track("1.1", {}, start)
        broken = make_candidate("1.1:1", None, code="", status="provider_error", parent="initial")
        for cut_off, worth, count in ((False, None, 0), (True, "weak", 1)):
            found = policy.record_attempt(track, broken, start, None, start, 5, False, False, cut_off=cut_off)
            self.assertEqual((found, policy.weak.get("1.1", 0)), (worth, count))

    def test_priority_follows_worth_and_not_any_gain(self):
        policy = AdaptivePolicy(settings(explore_weight=0), "min")
        policy.gains, policy.rates = [10, 10, 10, 10], [1, 1, 1, 1]
        self.assertEqual(policy.reward(10, 10, True, False), 0.5)
        self.assertLess(policy.reward(1, 100, True, False), 0.01)
        self.assertGreater(policy.reward(90, 10, True, False), 0.89)
        self.assertEqual(policy.reward(-1, 10, False, False), 0)

    def test_a_waiting_combination_comes_before_a_redirect(self):
        policy = AdaptivePolicy(settings(), "min")
        track = Track("1.1", {}, make_candidate("initial", 100))
        policy.weak["1.1"] = 2
        self.assertTrue(policy.should_redirect(track))
        track.pair = (track.best, track.best, "note", ("OURS", "OFFER"))
        self.assertFalse(policy.should_redirect(track))

    def test_a_direction_in_use_is_not_new(self):
        body = dict(diagnosis="d", direction=WAY, seed="self")
        self.assertEqual(validate_redirect(body, {}, [dict(WAY, improvement="other"), {}])["seed"], "self")
        with self.assertRaisesRegex(ValueError, "already follows"):
            validate_redirect(body, {}, [dict(WAY)])


class Runs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve() / "run"

    def run_tracks(self, script, metric="min", **changes):
        job = task()
        initial = "2000\n" if metric == "min" else "-2000\n"
        job = type(job)(job.public, initial, metric, [0], artifact=job.artifact)
        report = Run(self.path, settings(**changes), job, Scripted(script=script), scorer=Lines()).execute()
        self.assertEqual(report, audit(self.path))
        return report

    @staticmethod
    def steps(gains, choose=None, sign=1):
        """Each round gains 10, or what `gains` says for it. `choose` picks the offer to combine, if any."""

        def script(req, work, cancel):
            if req.role == "receiver":
                offers = records(work)
                top = choose(offers) if choose else None
                chosen = {top: "combine"} if top else {}
                return reply(decisions(dict.fromkeys(offers, "ignore") | chosen))
            if req.role == "redirect":
                way = dict(WAY, representation=f"new for {req.actor} in {req.round}")
                return Reply(dict(diagnosis="stalled", direction=way, seed="self"), [dict(input=5, output=5)])
            if req.role == "worker":
                value = float((work / req.artifact).read_text().splitlines()[0])
                first = 1000 + 10 * TRACKS.index(req.actor)
                gain = gains.get(f"{req.actor}:{req.round}", 10)
                value = sign * first if req.round == 1 else value - sign * gain
                return edit(req, work, f"{value}\n{req.actor}:{req.round}\n")

        return script

    @staticmethod
    def choices(report):
        """What a run decided, without its clock."""
        kept = "parent", "reference", "score", "gain", "cost", "progress"
        rounds = [(row["id"], *(row[key] for key in kept)) for row in report["trace"]]
        return rounds, report["decisions"], report["redirections"], report["milestones"]

    def progress(self, report):
        return {row["id"]: row["progress"] for row in report["trace"] if row["progress"] != "ordinary"}

    def test_no_exchange_while_every_round_is_worth_it(self):
        report = self.run_tracks(self.steps({}))
        self.assertEqual(self.progress(report), {})
        self.assertEqual((report["calls"]["receiver"], report["calls"]["redirect"]), (0, 0))
        self.assertEqual((report["milestones"], report["decisions"]), ([], []))
        self.assertEqual({(row["gain"], row["cost"]) for row in report["trace"][4:]}, {(10, 100)})

    def test_one_weak_round_looks_around_and_two_change_the_direction(self):
        for metric, sign in (("min", 1), ("max", -1)):
            with self.subTest(metric):
                self.path = self.path.with_name(metric)
                # The largest idea of 2.2 is its second round, which is not its best candidate any more.
                script = self.steps({"2.2:2": 20, "2.1:3": 0, "2.1:4": 1}, sign=sign)
                report = self.run_tracks(script, metric)
                self.assertEqual(self.progress(report), {"2.1:3": "weak", "2.1:4": "weak"})
                (call,) = workspaces(Store(self.path), "receiver")
                self.assertEqual((call["actor"], call["round"]), ("2.1", 4))
                files = call["files"]
                shown = {p.split("/")[1]: parse(t) for p, t in files.items() if p.endswith("record.json")}
                del shown["record.json"]
                # Two offers at most, the largest gain first.
                self.assertEqual(
                    {slot: row["id"] for slot, row in shown.items()}, {"2.2": "2.2:2", "1.1": "1.1:2"}
                )
                self.assertIn("Slots: 2.2, 1.1\n", call["prompt"])
                self.assertEqual(shown["2.2"]["gain"], 20)
                known = replay(Store(self.path)).candidates
                self.assertEqual(
                    files["offers/2.2/idea.patch"],
                    unified_diff_text(known["2.2:1"].artifact, known["2.2:2"].artifact, "solution.txt"),
                )
                self.assertEqual([row["trigger"] for row in report["decisions"]], ["weak"])

                (call,) = workspaces(Store(self.path), "redirect")
                self.assertEqual((call["actor"], call["round"]), ("2.1", 5))
                ideas = [parse(line) for line in call["files"]["context/ideas.jsonl"].splitlines()]
                self.assertIn(
                    ("2.2:2", "2.2", 20, 100), [(r["id"], r["author"], r["gain"], r["cost"]) for r in ideas]
                )
                self.assertFalse({"2.1:1", "2.1:3", "2.1:4"} & {row["id"] for row in ideas})
                for name in TRACKS:
                    self.assertEqual(f"Track {name}:\n- Representation" in call["prompt"], name != "2.1")
                self.assertNotRegex(call["prompt"], r"\{\w*\}")
                for path, text in call["files"].items():
                    if path.startswith("frontier/") and path.endswith("record.json"):
                        stalled = parse(call["files"]["stalled/record.json"])["score"]
                        self.assertTrue(better(metric, parse(text)["score"], stalled))
                self.assertEqual([row["track"] for row in report["redirections"]], ["2.1"])

                write(self.path)
                stages = load(self.path)
                rows = {row["id"]: row for row in stages["worker_rounds"]["records"]}
                self.assertEqual([rows["2.1:3"][k] for k in ("gain", "progress")], [0, "weak"])
                # The round after the look pays for the look too.
                self.assertEqual(rows["2.1:4"]["cost"], 200)
                self.assertEqual({row["trigger"] for row in stages["exchanges"]["records"]}, {"weak"})
                summary = summarize(self.path)
                self.assertEqual(summary["progress"], {"ordinary": 18, "weak": 2})
                self.assertIn("Progress: ordinary=18, weak=2", format_summary(summary))

    def test_a_breakthrough_reaches_every_other_track_before_its_next_round(self):
        for ordered in (True, False):
            with self.subTest(ordered=ordered):
                self.path = self.path.with_name(f"ordered-{ordered}")
                report = self.run_tracks(
                    self.steps({"2.2:4": 100}, choose=lambda offers: "2.2"), rounds=7, ordered=ordered
                )
                self.assertEqual(self.progress(report)["2.2:4"], "breakthrough")
                found, following = None, {}
                for op, row in Store(self.path).read():
                    for event in exchanges(row):
                        if event["time"] == "2.2:4":
                            found = event
                    if op == "start" and found:
                        following.setdefault(row["effect"]["actor"], row["effect"])
                self.assertEqual(found["trigger"], "breakthrough")
                self.assertEqual(found["batches"], {name: {"2.2": "2.2:4"} for name in TRACKS[:3]})
                for name in TRACKS[:3]:
                    self.assertEqual(
                        (following[name]["role"], following[name]["milestone"]), ("receiver", "2.2:4")
                    )

    def test_a_worker_gets_the_patch_it_has_to_bring_across(self):
        script = self.steps({"2.2:4": 100}, choose=lambda offers: "2.2" if "2.2" in offers else None)
        self.run_tracks(script, rounds=6)
        known, seen = replay(Store(self.path)).candidates, set()
        for call in workspaces(Store(self.path)):
            patch = call["files"].get("reference/idea.patch")
            if not call["reference"]:
                self.assertIsNone(patch)
                continue
            owner = parse(call["files"]["reference/record.json"])["owner"]
            seen.add(owner)
            # A worker that starts from the offer has the idea already.
            self.assertEqual(patch is not None, owner == "OFFER")
            self.assertEqual("reference/idea.patch" in call["prompt"], owner == "OFFER")
            if patch:
                start = known[known[call["reference"]].start]
                self.assertEqual(
                    patch,
                    unified_diff_text(start.artifact, known[call["reference"]].artifact, "solution.txt"),
                )
        self.assertEqual(seen, {"OURS", "OFFER"})

    def test_an_unfinished_branch_is_measured_from_the_best(self):
        scores = {1: 900, 2: 1500, 3: 1200, 4: 850}

        def script(req, work, cancel):
            return edit(req, work, f"{scores[req.round]}\n" + f"line {req.round}\n" * 9)

        report = self.run_tracks(
            script, k=1, depth=0, rounds=4, directions=False, schedule="off", speculative_grace=3
        )
        rows = {row["id"]: (row["parent"], row["gain"], row["progress"]) for row in report["trace"]}
        # The third round gained 300 over the broken draft and nothing over the track's best.
        self.assertEqual(rows["solo:3"], ("solo:2", -300, "weak"))
        self.assertEqual(rows["solo:4"], ("solo:3", 50, "ordinary"))

    def test_an_idea_is_offered_once(self):
        for exchange in ("orchestrator", "score", "combine"):
            with self.subTest(exchange):
                self.path = self.path.with_name(exchange)
                gains = {f"1.1:{n}": 0 for n in range(2, 12)}
                report = self.run_tracks(self.steps(gains), rounds=11, exchange=exchange, max_redirects=0)
                self.assertTrue(report["decisions"])
                offered = [
                    (track, offer)
                    for op, row in Store(self.path).read()
                    for event in exchanges(row)
                    for track, batch in event["batches"].items()
                    for offer in batch.values()
                ]
                self.assertTrue(offered)
                self.assertEqual(len(offered), len(set(offered)))
                self.assertEqual(report["repeated_offers"], 0)
                if exchange != "orchestrator":
                    self.assertEqual(report["calls"]["receiver"], 0)

    def test_pause_resume_and_fork_decide_the_same(self):
        gains = {"2.1:3": 0, "2.1:4": 0, "2.2:5": 100, "1.2:5": 1, "1.2:6": 1}
        script = self.steps(gains, choose=lambda offers: min(offers))
        # A pause interrupts every call in flight, which changes the order the tracks finish in. With one
        # call at a time the order stays the same, and so must every decision. The large weight makes the
        # tracks take turns.
        single = dict(rounds=7, parallel=1, explore_weight=100)
        whole = self.run_tracks(script, **single)
        self.assertTrue(whole["decisions"] and whole["redirections"])
        for role, number in (("receiver", 4), ("receiver", 6), ("redirect", 5)):
            with self.subTest(role=role, number=number):
                self.path = self.path.with_name(f"paused-{role}-{number}")
                hit = []

                def pausing(req, work, cancel):
                    if (req.role, req.round) == (role, number):
                        hit.append(req.actor)
                        pause(self.path)
                    return script(req, work, cancel)

                stopped = self.run_tracks(pausing, **single)
                self.assertTrue(hit)
                self.assertEqual(stopped["stop"], "paused")
                done = Run.resume(
                    self.path,
                    task=replay(Store(self.path)).task,
                    provider=Scripted(script=script),
                    scorer=Lines(),
                ).execute()
                self.assertEqual(done, audit(self.path))
                self.assertEqual(self.choices(done), self.choices(whole))
        source, self.path = self.path.with_name("run"), self.path.with_name("forked")
        fork(source, self.path, rounds=9)
        report = Run.resume(
            self.path, task=replay(Store(source)).task, provider=Scripted(script=script), scorer=Lines()
        ).execute()
        self.assertEqual((report["stop"], report), ("rounds", audit(self.path)))
        self.assertEqual(report["trace"][: len(whole["trace"])], whole["trace"])

    def test_the_preview_does_not_guess(self):
        plan = preview(settings())
        self.assertIsNone(plan["calls"]["receiver"])
        self.assertIsNone(plan["possible_exchange_batches"])
        self.assertEqual((plan["exchange"], plan["expected_tokens"]), ("orchestrator", "unknown"))
        self.assertEqual(preview(settings(schedule="off"))["calls"]["receiver"], 0)
        # Any depth works, because there are no levels to schedule.
        self.assertEqual(settings(depth=3).milestones(), {})


if __name__ == "__main__":
    unittest.main()
