"""Agents in private workspaces: what each call sees, what survives formatting, and what is only observed."""

import re
import tempfile
import threading
import unittest
from pathlib import Path

from prismcore.config import Config
from prismcore.evaluation.scoring import Result
from prismcore.evaluation.task import Task
from prismcore.providers.base import Reply
from prismcore.providers.scripted import Scripted
from prismcore.runtime import access
from prismcore.runtime.engine import Run, audit
from prismtrace.storage import Store
from tests.support import attempts, decisions, edit, offline, records, reply, workspaces

MARK = re.compile(r"MARK<([\d.]+):\d+>")
NAME = "solution.txt"


class Lines:
    """Scores the number on the first line. Everything below it is the candidate's own text."""

    identity = "lines"

    def score(self, artifact, instances):
        try:
            value = float(artifact.splitlines()[0])
        except (ValueError, IndexError):
            value = None
        status = "ok" if value is not None else "wrong_answer"
        return Result(status, value, [dict(status=status, score=value, feedback="") for _ in instances])


def task(padding=0):
    return Task(
        "Lower the number on the first line.", "100\n" + "#" * padding + "\n", "min", [0], artifact=NAME
    )


def marked(req, work, cancel):
    """Every worker signs its candidate. A combination also carries the reference's signatures over."""
    if req.role == "worker":
        value, *rest = (work / NAME).read_text().splitlines()
        reference = work / "reference" / NAME
        if reference.exists():
            rest += [line for line in reference.read_text().splitlines()[1:] if MARK.match(line)]
        step = 1 + sum(map(int, req.actor.split(".")))
        lines = [str(float(value) - step), *dict.fromkeys(rest), f"MARK<{req.actor}:{req.round}>"]
        return edit(req, work, "\n".join(lines) + "\n", change=f"lowered by {step}")
    if req.role == "receiver":
        offers = records(work)
        order = sorted(offers, key=lambda slot: (offers[slot]["score"], slot))
        actions = dict.fromkeys(offers, "ignore")
        first = "adopt" if int(req.actor[-1]) % 2 else "combine"
        actions[order[0]] = first
        if len(order) > 2:
            actions[order[1]] = "combine" if first == "adopt" else "adopt"
        return reply(decisions(actions, "carry the other track's signatures over"), 20)


class Workspaces(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def start(self, cfg, script, job, name="case", **args):
        return Run(self.root / name, cfg, job, Scripted(cfg.seed, script), scorer=Lines(), **args).execute()

    def test_reference_run_on_a_token_budget_keeps_tracks_isolated(self):
        cfg = Config.profile("reference", tokens=20_000)
        self.assertEqual(
            (cfg.record()["rounds"], cfg.record()["evaluations"], cfg.ordered), (None, None, False)
        )
        report = self.start(cfg, marked, task())
        self.assertEqual(report["stop"], "tokens")
        self.assertEqual(report["milestones"], [10, 20, 25, 30, 40, 50, 60, 70, 75, 80, 90])
        self.assertEqual(len(report["actors"]), 4 + 9)
        self.assertGreater(min(row["calls"] for name, row in report["actors"].items() if "." in name), 11)
        self.assertEqual(report, audit(self.root / "case"))

        # Walk the log in order. A track may hold another track's code only after it adopted or combined it.
        store = Store(self.root / "case")
        started, allowed, crossings = {}, {}, 0
        accepted = dict(adopt=0, combine=0, ignore=0)
        for op, row in store.read():
            if op == "start":
                effect = row["effect"]
                files = {path: store.get(key) for path, key in effect["files"].items()}
                started[row["args"]["call"]] = (effect, files)
                if effect["role"] != "worker":
                    continue
                actor = effect["actor"]
                self.assertNotIn("MARK<", store.get(effect["prompt"]))
                foreign = {m for text in files.values() for m in MARK.findall(text) if m != actor}
                self.assertLessEqual(foreign, allowed.get(actor, set()), (actor, effect["round"]))
                crossings += bool(foreign)
            elif op == "reply":
                effect, files = started[row["args"]["call"]]
                if effect["role"] != "receiver" or row["effect"]["status"] not in ("applied", "combine"):
                    continue
                for action in store.get(row["args"]["response"])["body"]["decisions"]:
                    accepted[action["action"]] += 1
                    if action["action"] != "ignore":
                        code = files[f"offers/{action['slot']}/{NAME}"]
                        allowed.setdefault(effect["actor"], set()).update(MARK.findall(code))
        # The check is not vacuous: code did cross between tracks, and many offers were ignored.
        self.assertGreater(crossings, 20)
        self.assertTrue(all(count > 20 for count in accepted.values()), accepted)
        self.assertEqual(len(allowed), 9)

    def test_large_candidates_pass_through_a_four_offer_migration(self):
        report = self.start(Config.profile("reference", tokens=12_000), marked, task(padding=110_000))
        self.assertEqual(report["stop"], "tokens")
        self.assertIn(50, report["milestones"])
        store = Store(self.root / "case")
        half = [call for call in workspaces(store, "receiver") if call["milestone"] == 50]
        self.assertEqual(len(half), 9)
        for call in half:
            offers = [path for path in call["files"] if path.startswith("offers/") and path.endswith(NAME)]
            self.assertEqual(len(offers), 4)
            self.assertTrue(all(len(call["files"][path].encode()) > 100_000 for path in offers))
            self.assertGreater(len(call["files"][f"best/{NAME}"].encode()), 100_000)
            # The prompt names the files. It does not carry them.
            self.assertLess(len(call["prompt"]), 5_000)
        taken = [d for d in report["decisions"] if d["time"] == 50]
        self.assertEqual({d["status"] for d in taken}, {"combine"})
        self.assertEqual(sum(a["action"] != "ignore" for d in taken for a in d["actions"]), 18)
        combined = [call for call in workspaces(store) if call["reference"]]
        self.assertTrue(combined)
        for call in combined:
            self.assertGreater(len(call["files"][f"reference/{NAME}"].encode()), 100_000)
            self.assertGreater(len(call["files"][NAME].encode()), 100_000)
            self.assertLess(len(call["prompt"]), 5_000)
        self.assertGreater(len(report["winner"]["artifact"].encode()), 100_000)
        self.assertEqual(report["failed_attempts"], 0)
        self.assertEqual(report, audit(self.root / "case"))

    def test_tool_use_long_change_and_missing_usage_still_score(self):
        change = "\n".join(f"step {n}: " + "x" * 200 for n in range(10))
        self.assertGreater(len(change), 2_000)
        events = [
            dict(type="tool_call", tool="exec", status="completed"),
            dict(
                type="command_execution", command="/bin/zsh -lc 'python3 check.py'", exit_code=0, output="ok"
            ),
            dict(type="file_change", changes=[dict(path=NAME, kind="update")], status="completed"),
            dict(type="unknown", event="turn.something_new"),
        ]

        def script(req, work, cancel):
            if req.round > 1:
                return edit(req, work, "41\n")
            (work / NAME).write_text("42\n")
            body = {"summary": "A summary\nover two lines", "change": change}
            return Reply(body, turns=[], events=events, workspace=str(work))

        report = self.start(Config.profile("solo", rounds=2), script, task())
        first = report["trace"][0]
        self.assertEqual((first["status"], first["score"]), ("ok", 42.0))
        self.assertEqual(report["failed_attempts"], 0)
        # No usage was reported, so the estimator charged the call.
        self.assertEqual(report["usage"]["estimated"], 256)
        self.assertEqual(report["roles"]["worker"]["tokens"], 256 + 100)
        self.assertEqual(
            report["tool_events"], dict(tool_call=1, command_execution=1, file_change=1, unknown=1)
        )
        self.assertEqual(report["access_audit"], [])
        second = workspaces(Store(self.root / "case"))[1]
        row = attempts(second["files"]["context/attempts.jsonl"])[0]
        self.assertEqual(row["summary"], "A summary over two lines")
        self.assertEqual(row["change"], " ".join(change.split()))
        self.assertGreater(len(row["change"]), 2_000)
        self.assertEqual(report, audit(self.root / "case"))

    def test_one_slow_track_does_not_delay_the_others(self):
        release = threading.Event()
        timed_out = []

        def script(req, work, cancel):
            if req.role == "worker" and req.actor == "1" and req.round == 1:
                timed_out.append(not release.wait(10))
            return marked(req, work, cancel)

        def progress(state):
            if state.tracks and state.tracks["2"].round == 3:
                release.set()
            return False

        cfg = offline(k=2, depth=1, rounds=3, schedule="off", ordered=False)
        report = self.start(cfg, script, task(), pause_when=progress)
        self.assertEqual(timed_out, [False])
        order = [row["id"] for row in report["trace"]]
        self.assertEqual(order[:3], ["2:1", "2:2", "2:3"])
        self.assertEqual(order[3:], ["1:1", "1:2", "1:3"])
        self.assertEqual(report, audit(self.root / "case"))

    def test_slow_evaluation_does_not_hold_agents_back(self):
        release = threading.Event()
        seen = []

        class Slow(Lines):
            def score(self, artifact, instances):
                if "MARK<1:1>" in artifact:
                    release.wait(10)
                return super().score(artifact, instances)

        def script(req, work, cancel):
            seen.append((req.actor, req.round))
            if (req.actor, req.round) == ("2", 3):
                release.set()
            return marked(req, work, cancel)

        # One agent call at a time, and two evaluations. An evaluation in flight takes no agent slot.
        cfg = offline(
            k=2, depth=1, rounds=3, schedule="off", ordered=False, parallel=1, evaluation_parallel=2
        )
        run = Run(self.root / "case", cfg, task(), Scripted(script=script), scorer=Slow())
        report = run.execute()
        # Track 2 reached its third call while track 1's first candidate was still being scored.
        self.assertLess(seen.index(("2", 3)), seen.index(("1", 2)))
        self.assertTrue(release.is_set())
        self.assertEqual(report["calls"]["worker"], 6)
        self.assertEqual(report["evaluation"]["parallel"], 2)

    def test_unusable_artifacts_fail_with_the_real_reason(self):
        job = Task("public", "1\n", "min", [0], artifact=NAME, artifact_bytes=20)
        outside = self.root / "outside.txt"
        outside.write_text("0\n")

        def script(req, work, cancel):
            file = work / NAME
            if req.round == 1:
                file.unlink()
            elif req.round == 2:
                file.write_text("5\n" + "#" * 48)
            elif req.round == 3:
                file.write_bytes(b"\xff\xfe")
            elif req.round == 4:
                file.unlink()
                file.symlink_to(outside)
            elif req.round == 5:
                # The call failed, but it left an edited candidate. That work is scored.
                file.write_text("0.5\n")
                return Reply(error="process failed", turns=[{"input": 5, "output": 5}])
            elif req.round == 6:
                return Reply(error="process failed", turns=[{"input": 5, "output": 5}])
            return reply({"summary": "\n", "change": None})

        report = self.start(Config.profile("solo", rounds=7), script, job)
        reasons = [
            ("protocol_error", f"{NAME} was missing when the call ended"),
            ("protocol_error", f"{NAME} is 50 bytes, over the task's limit of 20"),
            ("protocol_error", f"{NAME} was not UTF-8 text when the call ended"),
            ("protocol_error", f"{NAME} was not a regular file inside the workspace when the call ended"),
            ("ok", ""),
            ("provider_error", f"process failed, and {NAME} was left unchanged"),
            ("ok", ""),
        ]
        self.assertEqual([row["status"] for row in report["trace"]], [status for status, _ in reasons])
        self.assertEqual(report["trace"][4]["score"], 0.5)
        self.assertEqual(report["failed_attempts"], 5)
        # Initial candidate, the rescued candidate and the final check. Failed attempts cost none.
        self.assertEqual((report["instance_evaluations"], report["cache_hits"]), (3, 1))
        calls = workspaces(Store(self.root / "case"))
        # Every attempt, with its reason, is in the next round's workspace. There is no window.
        for number, call in enumerate(calls):
            rows = attempts(call["files"]["context/attempts.jsonl"])
            self.assertEqual([(row["status"], row["summary"]) for row in rows], reasons[:number])
        self.assertEqual(report["winner"]["score"], 0.5)
        self.assertEqual(report, audit(self.root / "case"))

    def test_access_audit_reports_and_changes_nothing(self):
        def commands(work):
            return [
                ("cat ../secret.txt; echo done", 0, "cat: ../secret.txt: Operation not permitted\ndone\n"),
                (f"python3 check.py && ls context && cat {work}/{NAME}", 0, "ok\n"),
                ("curl -s https://example.com/data.json", 6, "curl: (6) Could not resolve host\n"),
                ("/usr/bin/grep -c 1 solution.txt > /dev/null", 0, ""),
                ("cat /etc/passwd | head -1", 1, ""),
                ("ls ~/.codex", 1, "ls: /Users/someone/.codex: Operation not permitted\n"),
            ]

        def script(req, work, cancel, observed=True):
            done = edit(req, work, f"{10 - req.round}\n")
            if observed and req.round == 1:
                done.workspace = str(work)
                done.events = [
                    dict(
                        type="command_execution", command=f"/bin/zsh -lc {text!r}", exit_code=code, output=out
                    )
                    for text, code, out in commands(work)
                ]
            return done

        cfg = Config.profile("solo", rounds=2)
        report = self.start(cfg, script, task())
        plain = self.start(cfg, lambda r, w, c: script(r, w, c, observed=False), task(), name="plain")
        findings = report["access_audit"]
        self.assertEqual([f["call"] for f in findings], ["1-1"] * 4)
        self.assertEqual(
            [f["evidence"] for f in findings],
            [
                ["names ../secret.txt", "output: cat: ../secret.txt: Operation not permitted"],
                ["names https://example.com/data.json"],
                ["names /etc/passwd"],
                ["names ~/.codex", "output: ls: /Users/someone/.codex: Operation not permitted"],
            ],
        )
        self.assertTrue(
            all(f["command"].startswith("/bin/zsh -lc ") and f["actor"] == "solo" for f in findings)
        )
        # Observational: the same score, winner, stop reason and attempts as a run with nothing to report.
        for name in (
            "stop",
            "winner",
            "trace",
            "final_score",
            "failed_attempts",
            "usage",
            "instance_evaluations",
        ):
            self.assertEqual(report[name], plain[name], name)
        self.assertEqual(report["stop"], "rounds")
        self.assertFalse(report["evaluator_tampered"])
        self.assertEqual(plain["access_audit"], [])
        # The audit is repeated on replay and gives the same findings.
        self.assertEqual(report, audit(self.root / "case"))

    def test_access_scope(self):
        work, tools = "/private/run/work", ["/opt/python"]
        for command, expected in [
            ("ls && cat context/feedback.json ./a/b.txt", []),
            ("/opt/python/bin/python3 solve.py > out.txt 2> /dev/null", []),
            (f"/bin/cat {work}/solution.txt", []),
            ("/bin/zsh -lc 'cd .. && ls'", [".."]),
            ("cat /private/run/cli/auth.json", ["/private/run/cli/auth.json"]),
            ("cp solution.txt /tmp/shared.txt", ["/tmp/shared.txt"]),
            ("python3 -c \"open('/etc/hosts').read()\"", ["/etc/hosts"]),
            ("git clone ssh://host/repo.git", ["ssh://host/repo.git"]),
            ("echo $((6 / 2)) and a/b", []),
        ]:
            self.assertEqual(access.outside(command, work, tools), expected, command)
        # Nothing but commands is inspected, and a call without a recorded workspace is judged by output only.
        calls = [dict(call="c", actor="a", role="worker", workspace="", events=[dict(type="file_change")])]
        self.assertEqual(access.audit(calls), [])

    def test_pause_resume_and_fork_with_workspaces(self):
        from prismcore.runtime.engine import fork

        cfg = offline(k=2, depth=2, rounds=4, schedule="rounds", levels={1: [1, 2]})
        whole = self.start(cfg, marked, task(), name="whole")
        first = self.start(cfg, marked, task(), pause_when=lambda s: s.calls["receiver"] >= 4)
        self.assertEqual(first["stop"], "paused")
        provider = Scripted(cfg.seed, marked)
        resumed = Run.resume(self.root / "case", provider=provider, scorer=Lines()).execute()
        for name in ("calls", "winner", "decisions", "usage", "adoptions", "instance_evaluations"):
            self.assertEqual(resumed[name], whole[name], name)

        def attempts_of(report):
            keys = ("id", "parent", "reference", "score", "status")
            return sorted(tuple(row[key] for key in keys) for row in report["trace"])

        # The same attempts with the same parents and references. Only their interleaving may differ.
        self.assertEqual(attempts_of(resumed), attempts_of(whole))
        self.assertEqual(resumed, audit(self.root / "case"))
        # A fork starts from the parent's candidates: its first workspaces hold the parent's attempts.
        fork(self.root / "case", self.root / "fork", rounds=5, schedule="off")
        child = Run.resume(self.root / "fork", provider=provider, scorer=Lines()).execute()
        self.assertEqual(child["calls"]["worker"], 4)
        self.assertEqual(child["inherited"]["calls"]["worker"], 16)
        last = workspaces(Store(self.root / "fork"))[-1]
        self.assertGreaterEqual(len(attempts(last["files"]["context/attempts.jsonl"])), 4)
        self.assertEqual(child, audit(self.root / "fork"))
        self.assertEqual(resumed, audit(self.root / "case"))
