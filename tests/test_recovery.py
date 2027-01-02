import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path

from prismcore.evaluation.scoring import Scorer
from prismcore.evaluation.task import demo
from prismcore.providers.base import Reply
from prismcore.providers.scripted import Scripted
from prismcore.runtime.engine import Run, audit, fork, pause
from prismtrace.storage import Store
from tests.support import decisions, edit, offline, records, reply, workspaces


def script(req, work, cancel):
    """Only 1.1 has an idea in round 2. The others then combine it."""
    if req.role == "worker":
        if req.actor == "1.1" and req.round > 1:
            return edit(req, work, "[5,1,0]")
        return edit(req, work, "[5,0,0]" if req.actor.endswith("1") else "[0,5,0]")
    if req.role == "receiver":
        return reply(decisions(dict.fromkeys(records(work), "combine")))


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / "run"
        self.cfg = offline(k=2, depth=2, tokens=2500, parallel=4, stall_rounds=99)
        self.provider = Scripted(script=script)

    def start(self, **kwargs):
        return Run(self.path, self.cfg, demo(), self.provider, **kwargs).execute()

    def test_pause_after_decision(self):
        first = self.start(pause_when=lambda s: s.calls["receiver"] >= 1)
        self.assertEqual(first["stop"], "paused")
        after = Run.resume(self.path, provider=self.provider).execute()
        baseline = Run(self.root / "baseline", self.cfg, demo(), self.provider).execute()
        for name in ("calls", "trace", "winner", "decisions", "usage", "cache_hits"):
            self.assertEqual(after[name], baseline[name])
        self.assertEqual(sum(row["reference"] is not None for row in after["trace"]), 3)
        # The pairing made before the pause reached the resumed worker's workspace.
        paired = [w for w in workspaces(Store(self.path)) if w["reference"]]
        self.assertEqual(len(paired), 3)
        for call in paired:
            self.assertEqual(call["files"]["reference/note.md"], "use the other approach")
            self.assertNotEqual(call["files"]["reference/candidate.json"], call["files"]["candidate.json"])
        self.assertEqual(audit(self.path), after)
        with self.assertRaises(ValueError):
            Run.resume(self.path, provider=self.provider).execute()

    def test_pause_during_evaluation(self):
        started = threading.Event()
        release = threading.Event()

        class Delayed(Scorer):
            identity = "delayed"

            def __init__(self, task):
                super().__init__(task)
                self.identity = "delayed"
                self.count = 0

            def score(self, code, instances):
                self.count += 1
                if code == "[5,0,0]":
                    started.set()
                    release.wait(2)
                return super().score(code, instances)

        scorer = Delayed(demo())

        def request_pause():
            self.assertTrue(started.wait(2))
            pause(self.path)
            release.set()

        thread = threading.Thread(target=request_pause)
        thread.start()
        first = self.start(scorer=scorer)
        thread.join()
        self.assertEqual(first["stop"], "paused")
        after = Run.resume(self.path, provider=self.provider, scorer=scorer).execute()
        # Four different candidates with the initial one, and the final check.
        self.assertEqual(scorer.count, 5)
        self.assertEqual((after["stop"], after["instance_evaluations"]), ("tokens", 13))
        self.assertEqual(audit(self.path), after)

    def test_dirty_prefix_reconciliation_and_fork(self):
        self.start()
        log = self.path / "events"
        rows = log.read_bytes().splitlines(keepends=True)
        # Crash between journal completion and the first assignment export.
        cut = next(i for i, row in enumerate(rows) if json.loads(row)["op"] == "settle" and i > 12)
        log.write_bytes(b"".join(rows[:cut]))
        journal = self.path / "journal"
        journal_rows = journal.read_bytes().splitlines(keepends=True)
        # The evaluator had accepted the first four proposals before the first export.
        journal.write_bytes(b"".join(journal_rows[:10]))
        with self.assertRaises(ValueError):
            fork(self.path, self.root / "child")
        report = Run.resume(self.path, provider=self.provider).execute()
        self.assertEqual((report["stop"], report["instance_evaluations"]), ("tokens", 13))
        self.assertEqual(report, audit(self.path))

    def test_fork_and_identity(self):
        original = self.start(pause_when=lambda s: len(s.trace) >= 4)
        parent = (self.path / "events").read_bytes()
        child = self.root / "child"
        fork(self.path, child, tokens=900)
        result = Run.resume(child, provider=self.provider).execute()
        self.assertEqual(result["inherited"]["tokens"], original["usage"]["tokens"])
        self.assertEqual(result["stop"], "tokens")
        self.assertGreaterEqual(result["usage"]["tokens"], 900 - self.cfg.reserve)
        self.assertEqual((self.path / "events").read_bytes(), parent)
        self.assertEqual(audit(child), result)
        for config in (replace(self.cfg, seed=1), replace(self.cfg, model="other")):
            with self.assertRaises(ValueError):
                Run.resume(self.path, provider=self.provider, config=config).execute()
        with self.assertRaises(ValueError):
            Run.resume(
                self.path, provider=self.provider, task=replace(demo(), public="other"), approve="change"
            ).execute()
        changed = Run.resume(
            self.path,
            provider=self.provider,
            config=replace(self.cfg, effort="low"),
            approve="explicit effort change",
        ).execute()
        self.assertEqual(changed["stop"], "tokens")
        self.assertEqual(audit(self.path), changed)

    def test_readonly_and_tampering(self):
        self.start()
        store = Store(self.path)
        before = {p: p.read_bytes() for p in self.path.rglob("*") if p.is_file()}
        audit(self.path)
        self.assertEqual(before, {p: p.read_bytes() for p in self.path.rglob("*") if p.is_file()})
        rows = store.read()
        # A recorded workspace file: the candidate one worker started from.
        name = "context/attempts.jsonl"
        target = next(
            n for n, (op, data) in enumerate(rows) if op == "start" and data["effect"]["round"] == 2
        )
        key = rows[target][1]["effect"]["files"][name]
        (store.blobs / key).write_text("{}")
        with self.assertRaises(ValueError):
            audit(self.path)
        (store.blobs / key).write_bytes(before[store.blobs / key])
        # Rehash a changed file to exercise semantic replay, not just corruption detection:
        # the audit rebuilds every request and compares each file with what was stored.
        modified = store.put("altered")
        (self.path / "events").write_bytes(b"")
        store.tails.clear()
        for n, (op, data) in enumerate(rows):
            if n == target:
                data["effect"]["files"][name] = modified
            store.append(op, data)
        with self.assertRaisesRegex(ValueError, "replay"):
            audit(self.path)
        (self.path / "events").write_bytes(before[self.path / "events"])
        journal = self.path / "journal"
        journal.write_bytes(b"".join(journal.read_bytes().splitlines(keepends=True)[:-1]))
        with self.assertRaises(ValueError):
            audit(self.path)

    def test_seeded_runs(self):
        reports = [Run(self.root / str(n), offline(seed=31), demo()).execute() for n in range(2)]
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(reports[0], audit(self.root / "0"))

    def test_resume_after_durable_final_result(self):
        original = self.start()
        source = self.path / "events"
        lines = source.read_bytes().splitlines(keepends=True)
        source.write_bytes(b"".join(lines[:-2]))
        recovered = Run.resume(self.path, provider=self.provider).execute()
        self.assertEqual(original, recovered)
        self.assertEqual(recovered, audit(self.path))

    def test_provider_version_requires_approval(self):
        self.start(pause_when=lambda state: len(state.trace) >= 4)
        changed = Scripted(script=script)
        changed.identity = "new-version"
        with self.assertRaises(ValueError):
            Run.resume(self.path, provider=changed).execute()
        after = Run.resume(self.path, provider=changed, approve="compatible provider update").execute()
        self.assertEqual(after["stop"], "tokens")
        self.assertEqual(after, audit(self.path))

    def test_fork_chains_and_manifest_identity(self):
        self.start(pause_when=lambda state: len(state.trace) >= 4)
        child = self.root / "branch"
        fork(self.path, child, tokens=900)
        result = Run.resume(child, provider=self.provider).execute()
        fork(child, self.root / "next", tokens=800)
        grandchild = Run.resume(self.root / "next", provider=self.provider).execute()
        self.assertEqual(
            grandchild["inherited"]["tokens"], result["usage"]["tokens"] + result["inherited"]["tokens"]
        )
        self.assertEqual(grandchild, audit(self.root / "next"))

    def test_runtime_change_requires_approval(self):
        from unittest.mock import patch

        from prismcore.runtime.engine import identity

        self.start(pause_when=lambda state: len(state.trace) >= 4)
        runtime = identity()
        runtime["methods"]["runtime"] = "new-runtime"
        with patch("prismcore.runtime.engine.identity", return_value=runtime):
            with self.assertRaises(ValueError):
                Run.resume(self.path, provider=self.provider).execute()
            result = Run.resume(self.path, provider=self.provider, approve="compatible runtime").execute()
            self.assertEqual(audit(self.path), result)
        runtime["methods"]["search"] = "new-method"
        with patch("prismcore.runtime.engine.identity", return_value=runtime):
            with self.assertRaises(ValueError):
                Run.resume(self.path, provider=self.provider, approve="change").execute()

    def test_fork_inside_parent_is_refused(self):
        self.start()
        with self.assertRaises(ValueError):
            fork(self.path, self.path / "child")
        self.assertFalse((self.path / "child").exists())

    def test_failed_first_direction_does_not_end_the_run(self):
        seen = {"root": 0}

        def once(req, work, cancel):
            if req.role == "root":
                seen["root"] += 1
                if seen["root"] == 1:
                    return Reply(error="turn failed", fault="transient", refused=True, duration=0.01)
            return script(req, work, cancel)

        cfg = offline(k=2, depth=1, tokens=500)
        report = Run(self.path, cfg, demo(), Scripted(script=once)).execute()
        self.assertNotEqual(report["stop"], "invalid_direction")
        self.assertEqual(report["stop"], "tokens")
        self.assertEqual(report["calls"]["root"], 2)
        self.assertGreaterEqual(report["calls"]["worker"], 2)
        self.assertEqual(audit(self.path), report)

    def test_usage_limit_pauses_after_the_first_refusal(self):
        workers = {"n": 0}

        def limited(req, work, cancel):
            if req.role == "worker":
                workers["n"] += 1
                return Reply(error="usage limit", fault="limit", refused=True, duration=0.01)
            return script(req, work, cancel)

        cfg = offline(k=2, depth=1, parallel=1)
        report = Run(self.path, cfg, demo(), Scripted(script=limited)).execute()
        self.assertEqual(report["stop"], "paused")
        self.assertEqual(workers["n"], 1)
        self.assertEqual(report["calls"]["worker"], 1)
        self.assertEqual(report["trace"], [])
        self.assertEqual(audit(self.path)["stop"], "paused")

    def test_outage_pauses_without_wasting_rounds_or_losing_exchange(self):
        fail = {"on": False}

        def flaky(req, work, cancel):
            if fail["on"] and req.role in ("worker", "receiver"):
                return Reply(error="turn failed", fault="transient", refused=True, duration=0.01)
            return script(req, work, cancel)

        cfg = replace(self.cfg, outage=0.3, backoff=0.05)
        first = Run(
            self.path, cfg, demo(), Scripted(script=flaky), pause_when=lambda s: len(s.trace) >= 8
        ).execute()
        self.assertEqual(first["stop"], "paused")
        fail["on"] = True
        paused = Run.resume(self.path, provider=Scripted(script=flaky)).execute()
        self.assertEqual(paused["stop"], "paused")
        # Refused tries cost nothing and end no round.
        self.assertEqual(paused["usage"]["tokens"], first["usage"]["tokens"])
        self.assertTrue(paused["held"])
        self.assertEqual([row["id"] for row in paused["trace"]], [row["id"] for row in first["trace"]])
        fail["on"] = False
        after = Run.resume(self.path, provider=Scripted(script=flaky)).execute()
        self.assertEqual(after["stop"], "tokens")
        self.assertTrue(after["decisions"])
        self.assertTrue(any(row["reference"] for row in after["trace"]))
        self.assertEqual(audit(self.path), after)
