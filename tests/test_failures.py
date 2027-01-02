"""Failure handling: retries, resumes, classification, the end of a segment and calls that fail alone."""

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

from prismcore.config import SCRIPTED
from prismcore.evaluation.scoring import Scorer
from prismcore.evaluation.task import demo
from prismcore.providers.base import Reply, Request
from prismcore.providers.scripted import Scripted
from prismcore.runtime.engine import Run, audit, pause
from prismtrace.storage import Store
from tests.support import decisions, edit, live, offline, own_code, records, reply, rounds, stub, workspaces

ROOT = Path(__file__).parents[1]
DROPPED = "stream disconnected before completion: stream closed before response.completed"

# One stub for every try of one call. PLAN names what each try does, in order.
TRIES = """
root = pathlib.Path(__file__).parent
log = root / 'tries.jsonl'
seen = log.read_text().splitlines() if log.exists() else []
step = json.loads((root / 'plan.json').read_text())[len(seen)]
candidate = pathlib.Path('candidate.json')
schema = pathlib.Path(sys.argv[sys.argv.index('--output-schema') + 1])
catalog = next(a for a in sys.argv if a.startswith('model_catalog_json=')).split('=', 1)[1]
with log.open('a') as out:
    print(json.dumps(dict(found=candidate.read_text(), pid=os.getpid(), linked=linked,
          workspace=sorted(p.name for p in pathlib.Path.cwd().iterdir()), schema=json.loads(schema.read_text())['required'],
          catalog=pathlib.Path(json.loads(catalog)).read_text(), env=sorted(os.environ))), file=out)
(home / 'left-behind').write_text('by an earlier try')
sys.stdin.read()
show(type='thread.started', thread_id='example')
show(type='turn.started')
if step == 'hang':
    candidate.write_text('[5,0,0]')
    (root / 'edited').write_text('')
    import time
    time.sleep(60)
elif step == 'drop':
    candidate.write_text('[5,0,0]')
    show(type='item.completed', item=dict(id='i1', type='file_change', changes=[], status='completed'))
    show(type='error', message=DROPPED)
    show(type='turn.failed', error=dict(message=DROPPED))
    sys.exit(1)
elif step == 'silent':
    candidate.write_text('[5,0,0]')
else:
    candidate.write_text('[5,5,2]')
    show(type='item.completed', item=dict(id='i2', type='agent_message', text=json.dumps(dict(summary='s', change='c'))))
show(type='turn.completed', usage=dict(input_tokens=50, output_tokens=50))
"""


def planned(root, *plan, **settings):
    (root / "plan.json").write_text(json.dumps(plan))
    return stub(root, f"DROPPED = {DROPPED!r}\n" + TRIES, **settings)


def main(root):
    """The process that the SIGKILL tests start and kill."""
    root = Path(root)
    plan = json.loads((root / "plan.json").read_text())
    one_round(Run(root / "run", live(), demo(), planned(root, *plan)))


def one_round(run):
    """A plan of tries is for one round. The run then pauses with nothing left to do."""
    with rounds(1):
        return run.execute()


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / "run"

    def tries(self):
        return [json.loads(line) for line in (self.root / "tries.jsonl").read_text().splitlines()]

    def replies(self):
        store = Store(self.path)
        return [store.get(row["args"]["response"]) for op, row in store.read() if op == "reply"]


class LoginPath(Case):
    """Item 1: the real login path, with a stub binary and a fake auth file."""

    def test_dropped_connection_is_retried_in_the_same_workspace(self):
        provider = planned(self.root, "drop", "drop", "work")
        report = one_round(Run(self.path, live(), demo(), provider))
        self.assertEqual(len(report["trace"]), 1, self.replies()[-1]["diagnostic"])
        tries = self.tries()
        self.assertEqual([row["found"] for row in tries], ["[0,0,0]", "[5,0,0]", "[5,0,0]"])
        for row in tries:
            # The workspace is kept. Everything else is new for each try, and the login stays out of it.
            self.assertEqual(row["linked"], ["auth.json", "sessions"])
            self.assertEqual(row["workspace"], [".tmp", "candidate.json", "context"])
            self.assertEqual((row["schema"], row["catalog"]), (["summary", "change"], "{}"))
        self.assertEqual(report["winner"]["artifact"], "[5,5,2]")
        self.assertEqual((report["calls"]["worker"], report["failed_attempts"]), (3, 0))
        self.assertEqual(report, audit(self.path))

    def killed(self, *plan):
        """Start a run in its own process and SIGKILL it while the call works on its edited file."""
        (self.root / "plan.json").write_text(json.dumps(plan))
        code = f"from tests.test_failures import main; main({str(self.root)!r})"
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(ROOT / "src"), str(ROOT)]))
        run = subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, env=env, stderr=subprocess.PIPE)
        self.addCleanup(run.stderr.close)
        deadline = time.monotonic() + 20
        while not (self.root / "edited").exists():
            if run.poll() is not None or time.monotonic() > deadline:
                run.kill()
                self.fail(f"the call never started: {run.stderr.read().decode()[-2000:]}")
            time.sleep(0.02)
        run.send_signal(signal.SIGKILL)
        run.wait()
        os.kill(self.tries()[-1]["pid"], signal.SIGKILL)

    def test_sigkill_and_resume(self):
        self.killed("hang", "work")
        report = one_round(Run.resume(self.path, provider=planned(self.root, "hang", "work")))
        self.assertEqual([row["found"] for row in self.tries()], ["[0,0,0]", "[5,0,0]"])
        self.assertEqual(report["winner"]["artifact"], "[5,5,2]")
        # The killed call is charged from its real elapsed time, and the retry once.
        self.assertEqual(report["calls"]["worker"], 2)
        self.assertGreater(report["usage"]["estimated"], 0)
        self.assertEqual(report, audit(self.path))

    def test_sigkill_during_a_retry_charges_the_retry(self):
        plan = ("drop", "hang", "work")
        self.killed(*plan)
        report = one_round(Run.resume(self.path, provider=planned(self.root, *plan)))
        self.assertEqual([row["found"] for row in self.tries()], ["[0,0,0]", "[5,0,0]", "[5,0,0]"])
        self.assertEqual(report["calls"]["worker"], 3)
        self.assertEqual(report, audit(self.path))

    def test_stand_in_and_login_share_their_setup(self):
        work = Request("worker", "solo", 1, "p", {"candidate.json": "[0,0,0]"}, "candidate.json", True)
        seen = []
        for name, settings in (("login", {}), ("standin", dict(endpoint="http://127.0.0.1:9/v1"))):
            root = self.root / name
            root.mkdir()
            provider = planned(root, "drop", "work", **settings)
            for _ in range(2):
                last = provider.call(work, threading.Event(), root / "call")
            self.assertEqual(last.error, "", last.diagnostic)
            rows = [json.loads(line) for line in (root / "tries.jsonl").read_text().splitlines()]
            self.assertEqual(
                [row["linked"] for row in rows],
                [["auth.json", "sessions"] if name == "login" else ["sessions"]] * 2,
            )
            seen.append([{k: v for k, v in row.items() if k not in ("pid", "linked")} for row in rows])
        self.assertEqual(*seen)

    def test_unavailable_login_is_an_authentication_failure(self):
        provider = planned(self.root, "work")
        text = provider.binary.read_text().replace(
            "print('Logged in using ChatGPT')", "print('Not logged in')"
        )
        provider.binary.write_text(text)
        report = Run(self.path, live(), demo(), provider).execute()
        self.assertEqual((report["stop"], report["calls"]["recon"]), ("paused", 1))
        self.assertEqual(self.replies()[-1]["fault"], "auth")
        self.assertEqual(report["usage"]["tokens"], 0)


class SegmentEnd(Case):
    """Item 2: while a call is held the segment can only pause. Resume ends it with the real reason."""

    def two_tracks(self, cause, **settings):
        """Track 1 spends the budget. Track 2 is the last call in flight and fails because of `cause`."""
        spent, fixed = threading.Event(), threading.Event()

        def script(req, work, cancel):
            if req.role != "worker":
                return None
            if req.actor == "1":
                return edit(req, work, "[1,0,0]", tokens=500)
            if fixed.is_set():
                return edit(req, work, "[5,5,2]")
            spent.wait(5)
            if cause == "pause":
                pause(self.path)
                cancel.wait(5)
                return Reply(error="interrupted", turns=[{"input": 10}])
            return Reply(error="failed", fault=cause, refused=True, duration=0.01)

        def watch(state):
            if state.trace:
                spent.set()
            return False

        cfg = offline(k=2, depth=1, ordered=False, **settings)
        report = Run(self.path, cfg, demo(), Scripted(script=script), pause_when=watch).execute()
        fixed.set()
        return report, Scripted(script=script)

    def test_held_call_after_the_budget_is_spent(self):
        for cause in ("limit", "transient", "pause"):
            with self.subTest(cause):
                self.path = self.root / cause
                report, provider = self.two_tracks(cause, tokens=400, reserve=10, outage=0.3, grace=0)
                self.assertEqual(report["stop"], "paused")
                self.assertGreaterEqual(report["usage"]["tokens"], 400)
                self.assertEqual(json.loads((self.path / "report.json").read_text()), report)
                self.assertEqual(audit(self.path), report)
                after = Run.resume(self.path, provider=provider).execute()
                self.assertEqual(after["stop"], "tokens")
                self.assertEqual([row["id"] for row in after["trace"]], ["1:1", "2:1"])
                self.assertEqual(after["winner"]["artifact"], "[5,5,2]")
                self.assertEqual(audit(self.path), after)

    def test_changed_evaluator_with_a_held_call(self):
        class Changed(Scorer):
            changed = False

            def intact(self):
                return not self.changed

        scorer = Changed(demo())

        def script(req, work, cancel):
            if req.role != "worker":
                return None
            scorer.changed = True
            return Reply(error="usage limit", fault="limit", refused=True, duration=0.01)

        report = Run(self.path, offline("solo"), demo(), Scripted(script=script), scorer=scorer).execute()
        self.assertEqual(
            (report["stop"], report["evaluator_tampered"], report["winner"]), ("paused", True, None)
        )
        with self.assertRaisesRegex(ValueError, "evaluator changed"):
            Run.resume(self.path, provider=Scripted(script=script), scorer=scorer).execute()

    def test_a_pause_does_not_wait_for_a_pending_retry(self):
        def script(req, work, cancel):
            if req.role != "worker":
                return None
            threading.Timer(0.2, pause, [self.path]).start()
            return Reply(error="failed", fault="transient", refused=True, duration=0.01)

        began = time.monotonic()
        cfg = offline("solo", backoff=8, outage=60)
        report = Run(self.path, cfg, demo(), Scripted(script=script)).execute()
        self.assertEqual(report["stop"], "paused")
        self.assertLess(time.monotonic() - began, 4)

    def test_a_finished_run_does_not_wait_for_a_resting_track(self):
        def script(req, work, cancel):
            if req.role == "worker" and req.actor == "1":
                return Reply(error="invalid request", fault="request", refused=True, duration=0.01)
            if req.role == "worker":
                return edit(req, work, "[5,5,2]", tokens=500)

        began = time.monotonic()
        cfg = offline(k=2, depth=1, ordered=False, backoff=8, outage=60, tokens=400, reserve=10)
        report = Run(self.path, cfg, demo(), Scripted(script=script)).execute()
        self.assertEqual(report["stop"], "tokens")
        self.assertLess(time.monotonic() - began, 4)


REPLAY = """
root = pathlib.Path(__file__).parent
sys.stdin.read()
said = json.loads((root / 'said.json').read_text())
sys.stdout.write(said['stdout'])
sys.stderr.write(said['stderr'])
sys.exit(said['code'])
"""


class Classification(Case):
    """Item 3: only the CLI's own error events and stderr decide the class of a failure."""

    def setUp(self):
        super().setUp()
        self.provider = stub(self.root, REPLAY)
        self.request = Request("worker", "solo", 1, "p", {"candidate.json": "[0]"}, "candidate.json", True)

    def said(self, *events, stderr="", code=1):
        head = [dict(type="thread.started", thread_id="t"), dict(type="turn.started")]
        text = "".join(json.dumps(event) + "\n" for event in [*head, *events])
        (self.root / "said.json").write_text(json.dumps(dict(stdout=text, stderr=stderr, code=code)))
        return self.provider.call(self.request, threading.Event())

    def failed(self, message, *before, stderr=""):
        events = [dict(type="error", message=message), dict(type="turn.failed", error=dict(message=message))]
        return self.said(*before, *events, stderr=stderr)

    NOISE = "1403 1429 4011 login quota 401 403 429 status 401 rate limit unauthorized context window"

    def test_transcript_words_do_not_decide(self):
        transcript = [
            dict(type="thread.started", thread_id="01401-1403-4290-429"),
            dict(
                type="item.completed",
                item=dict(
                    id="429", type="command_execution", command="login quota", aggregated_output=self.NOISE
                ),
            ),
            dict(type="item.completed", item=dict(id="401", type="agent_message", text=self.NOISE)),
            dict(type="turn.completed", usage=dict(input_tokens=1403, output_tokens=429)),
            dict(type="turn.started"),
        ]
        reply = self.failed(DROPPED, *transcript[1:])
        self.assertEqual(reply.fault, "transient")
        # Digits and words inside the CLI's own message are not codes either.
        for message in (
            f"{DROPPED} (request 1403-1429-4011, login quota)",
            "stream disconnected before completion: upstream said status 429 Too Many Requests",
            "error sending request for url (http://127.0.0.1:4010/v1/responses?id=1429)",
            "unexpected status 500 Internal Server Error: login quota 1403 rate limit, url: http://127.0.0.1:4290/v1",
            "exceeded retry limit, last status: 503 Service Unavailable. Check your provider's rate limits.",
        ):
            self.assertEqual(self.failed(message).fault, "transient", message)
        dropped = self.said(stderr="1403 1429 4011 login quota\nconnection reset by peer\n")
        self.assertEqual(dropped.fault, "transient")

    def test_real_errors_keep_their_class(self):
        # The wording is what codex-cli 0.180.0 prints for each response of a local server.
        url = "url: http://127.0.0.1:59659/v1/responses"
        limits = "Try again later. If this keeps happening, check your provider's rate limits."
        cases = {
            "auth": [
                f"unexpected status 401 Unauthorized: Incorrect API key provided, {url}",
                f"unexpected status 403 Forbidden: Country not supported, {url}",
                "Your access token could not be refreshed. Please log out and sign in again.",
            ],
            "limit": [
                f"exceeded retry limit, last status: 429 Too Many Requests. {limits}",
                "You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro) or try again later.",
                "rate limit exceeded: Rate limit reached. Please try again in 1s",
                "Quota exceeded. Check your plan and billing details.",
            ],
            "request": [
                "Codex ran out of room in the model's context window. Start a new thread or clear earlier history.",
                "Invalid prompt: flagged as potentially violating our usage policy",
                "This request has been flagged for possible cybersecurity risk.",
                "stream disconnected before completion: Incomplete response returned, reason: content_filter",
                "Incomplete response returned, reason: max_output_tokens",
                '{"error": {"type": "invalid_request_error", "message": "Invalid schema", "param": null}}',
                f"unexpected status 413 Payload Too Large: too large, {url}",
            ],
            "transient": [
                f"unexpected status 408 Request Timeout: request timeout, {url}",
                "We’re currently experiencing high demand, which may cause temporary errors.",
                "Selected model is at capacity. Please try a different model.",
            ],
        }
        for fault, messages in cases.items():
            for message in messages:
                with self.subTest(message):
                    reply = self.failed(message)
                    self.assertEqual(reply.fault, fault)
                    self.assertIn(message, reply.error)
                    # Nothing was generated, so nothing is charged.
                    self.assertTrue(reply.refused)
        for stderr, fault in (
            ("ERROR unexpected status 401 Unauthorized", "auth"),
            ("Error: 429 Too Many Requests", "limit"),
            ("Error: Not logged in", "auth"),
        ):
            self.assertEqual(self.said(stderr=stderr).fault, fault, stderr)

    def test_finished_turn_without_a_message_is_unusable_output(self):
        done = dict(type="turn.completed", usage=dict(input_tokens=5, output_tokens=5))
        reply = self.said(done, code=0)
        self.assertEqual((reply.fault, reply.refused), ("output", False))
        self.assertEqual(reply.turns[0]["input"], 5)

    def test_reconnected_turn_is_a_success(self):
        # The CLI reports each reconnection as an error event and then finishes the turn.
        text = json.dumps(dict(summary="s", change="c"))
        reply = self.said(
            dict(type="error", message=f"Reconnecting... 1/5 ({DROPPED})"),
            dict(type="item.completed", item=dict(id="i", type="agent_message", text=text)),
            dict(type="turn.completed", usage=dict(input_tokens=5, output_tokens=5)),
            code=0,
        )
        self.assertEqual((reply.error, reply.fault, reply.body["summary"]), ("", "", "s"))

    def test_connection_dropped_after_work_is_charged(self):
        work = dict(type="item.completed", item=dict(id="i", type="command_execution", command="ls"))
        reply = self.failed(DROPPED, work)
        self.assertEqual((reply.fault, reply.refused, reply.turns), ("transient", False, [{}]))


class SilentTurn(Case):
    def test_edited_artifact_of_a_silent_turn_is_scored(self):
        report = one_round(Run(self.path, live(), demo(), planned(self.root, "silent", "work")))
        self.assertEqual(report["calls"]["worker"], 1)
        self.assertEqual((report["trace"][0]["status"], report["winner"]["artifact"]), ("ok", "[5,0,0]"))
        self.assertEqual(report, audit(self.path))


class OneCall(Case):
    """Items 4 and 5: a call that fails alone ends alone."""

    def nine(self, bad, number=3, **settings):
        """Nine tracks. `bad(req, work, cancel)` may answer for a call. Every other call succeeds, and 2.2 has
        an idea in its second round."""
        tries = []

        def script(req, work, cancel):
            answer = bad(req, work, cancel)
            if answer is not None:
                tries.append((req.role, req.actor, req.round))
                return answer
            if req.role == "worker":
                better = req.actor == "2.2" and req.round > 1
                return edit(req, work, "[5,5,3]" if better else own_code(req.actor))
            if req.role == "receiver":
                return reply(decisions(dict.fromkeys(records(work), "ignore")))

        cfg = offline(**(dict(tokens=100_000, ordered=False, stall_rounds=99) | settings))
        # A run that never stops on its own is stopped here, so the test fails instead of hanging.
        guard = dict(pause_when=lambda state: len(state.trace) > 200)
        with rounds(number):
            report = Run(self.path, cfg, demo(), Scripted(script=script), **guard).execute()
        self.assertEqual(audit(self.path), report)
        return report, tries

    @staticmethod
    def dropped():
        return Reply(error=DROPPED, fault="transient", refused=True, duration=0.01)

    def test_a_call_that_always_fails_stops_at_the_limit(self):
        def bad(req, work, cancel):
            if (req.role, req.actor, req.round) == ("worker", "1.1", 1):
                return self.dropped()

        report, tries = self.nine(bad)
        self.assertEqual(report["held"], [])
        self.assertEqual(len(tries), SCRIPTED["call_failures"])
        rows = {row["id"]: row for row in report["trace"]}
        self.assertEqual(len(rows), 27)
        self.assertEqual([rows[f"1.1:{n}"]["status"] for n in (1, 2, 3)], ["provider_error", "ok", "ok"])
        self.assertEqual(report["failed_attempts"], 1)
        # The next round reads the real reason.
        second = next(w for w in workspaces(Store(self.path)) if (w["actor"], w["round"]) == ("1.1", 2))
        self.assertIn(DROPPED, second["files"]["context/attempts.jsonl"])

    def test_the_edited_artifact_of_an_ended_call_is_scored(self):
        for fault in ("transient", "request"):
            with self.subTest(fault):
                self.path = self.root / fault

                def bad(req, work, cancel):
                    if (req.role, req.actor, req.round) == ("worker", "1.1", 1):
                        (work / req.artifact).write_text("[5,5,2]")
                        return Reply(error="rejected", fault=fault, refused=True, duration=0.01)

                report, tries = self.nine(bad)
                self.assertEqual(report["held"], [])
                self.assertEqual(len(tries), 1 if fault == "request" else SCRIPTED["call_failures"])
                self.assertEqual((report["winner"]["id"], report["failed_attempts"]), ("1.1:1", 0))

    def test_a_failing_receiver_changes_nothing_and_is_logged(self):
        def bad(req, work, cancel):
            if (req.role, req.actor) == ("receiver", "1.1"):
                return self.dropped()

        report, tries = self.nine(bad, number=4, explore_fixes=0)
        self.assertEqual(report["held"], [])
        self.assertEqual(len(tries), SCRIPTED["call_failures"])
        logged = [row for row in report["decisions"] if row["track"] == "1.1"]
        self.assertEqual([(row["status"], row["actions"]) for row in logged], [("provider_error", [])])
        self.assertIn(DROPPED, logged[0]["reason"])
        self.assertEqual(sum(row["id"].startswith("1.1:") for row in report["trace"]), 4)

    def test_a_rejected_direction_call_pauses_with_the_reason(self):
        fixed = []

        def script(req, work, cancel):
            if req.role == "root" and not fixed:
                return Reply(error="context window exceeded", fault="request", refused=True, duration=0.01)

        cfg = offline(k=2, depth=1, tokens=500)
        report = Run(self.path, cfg, demo(), Scripted(script=script)).execute()
        self.assertEqual((report["stop"], report["calls"]["root"]), ("paused", 1))
        held = [(row["role"], row["fault"], row["reason"]) for row in report["held"]]
        self.assertEqual(held, [("root", "request", "context window exceeded")])
        self.assertEqual(audit(self.path), report)
        fixed.append(True)
        after = Run.resume(self.path, provider=Scripted(script=script)).execute()
        self.assertEqual((after["stop"], after["held"]), ("tokens", []))

    def test_an_outage_wastes_no_round_even_past_the_limit(self):
        # Eight calls succeed just after the first failure. Then nothing does: that is an outage.
        def bad(req, work, cancel):
            if req.role == "worker" and (req.actor == "1.1" or req.round == 2):
                return self.dropped()

        report, tries = self.nine(bad, outage=1)
        self.assertEqual(report["stop"], "paused")
        self.assertGreater(tries.count(("worker", "1.1", 1)), SCRIPTED["call_failures"])
        self.assertEqual(report["failed_attempts"], 0)
        self.assertEqual(len(report["held"]), 9)

    def test_a_provider_that_rejects_everything_is_an_outage(self):
        # A rejected request costs nothing, so the budget alone would never end this.
        def bad(req, work, cancel):
            if req.role == "worker":
                return Reply(error="invalid request", fault="request", refused=True, duration=0.01)

        report, tries = self.nine(bad, number=10**6, k=1, depth=0, outage=0.5)
        self.assertEqual(report["stop"], "paused")
        self.assertLess(len(tries), 10)


if __name__ == "__main__":
    unittest.main()
