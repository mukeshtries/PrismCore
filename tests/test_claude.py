"""The Claude Code adapter. The real CLI runs against a local stand-in: no model, no login, no network."""

import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from itertools import count
from pathlib import Path
from unittest.mock import patch

from prismcore.cli import backend
from prismcore.config import SCRIPTED, Config
from prismcore.evaluation.task import demo
from prismcore.providers import messages
from prismcore.providers.base import Request
from prismcore.providers.claude import ANSWER, FOUND, KEY, TOKEN, TOOLS, Claude, classify, parse_stream
from prismcore.providers.cli import LoginError
from prismcore.runtime.engine import Run, audit
from prismtrace.serialization import encode
from prismtrace.storage import Store
from tests.support import ANALYSIS, PREFIX, PYTHON, check_sessions, live, nested_sandbox, offline, rounds

MODEL = "claude-sonnet-5-6"
MODEL_USAGE = {
    MODEL: dict(
        inputTokens=400,
        outputTokens=80,
        cacheReadInputTokens=40,
        cacheCreationInputTokens=28,
        thinkingTokens=9,
    )
}


def lines(*events):
    return "".join(encode(event) + "\n" for event in events)


def said(number, *blocks, model=MODEL, usage=None):
    usage = usage or dict(input_tokens=100, cache_creation_input_tokens=7, cache_read_input_tokens=10)
    return dict(
        type="assistant", message=dict(id=f"m{number}", model=model, content=list(blocks), usage=usage)
    )


def result(**fields):
    base = dict(type="result", subtype="success", is_error=False, modelUsage=MODEL_USAGE)
    return base | dict(structured_output=dict(summary="s", change="c")) | fields


def refusal(text, status=None, **fields):
    failed = dict(is_error=True, api_error_status=status, result=text, modelUsage={}, structured_output=None)
    return result(**(failed | fields))


class Stream(unittest.TestCase):
    def test_tool_use_and_usage(self):
        calls = [
            messages.tool(1, "Bash", command="cat x"),
            messages.tool(2, "Bash", command="exit 3"),
            messages.tool(3, "Edit", file_path="a.py", old_string="a", new_string="b"),
            messages.tool(4, "Read", file_path="../b"),
            messages.tool(5, "Bash", command="sleep 9"),
            messages.finish(summary="s", change="c"),
        ]
        answers = [
            dict(type="tool_result", tool_use_id="toolu_1", content=[dict(type="text", text="out")]),
            dict(type="tool_result", tool_use_id="toolu_2", content="Exit code 3\nbad", is_error=True),
            dict(type="tool_result", tool_use_id="toolu_3", content="ok"),
            dict(type="tool_result", tool_use_id="toolu_4", content="outside", is_error=True),
        ]
        events = [said(n, call) for n, call in enumerate(calls)]
        events += [dict(type="user", message=dict(role="user", content=[row])) for row in answers]
        reply = parse_stream(lines(dict(type="system", subtype="init"), *events, result()))
        self.assertEqual((reply.error, reply.body), ("", dict(summary="s", change="c")))
        # Input holds the cached and the newly cached tokens, as it does for Codex.
        self.assertEqual(
            reply.turns, [dict(input=468, cached_input_subset=40, output=80, reasoning_subset=9)]
        )
        self.assertEqual(
            reply.events,
            [
                dict(type="command_execution", command="cat x", output="out", exit_code=0),
                dict(type="command_execution", command="exit 3", output="Exit code 3\nbad", exit_code=3),
                dict(type="file_change", failed=False, path="a.py"),
                dict(type="read", failed=True, path="../b"),
                dict(type="command_execution", command="sleep 9", output=None, exit_code=None),
            ],
        )

    def test_failures(self):
        for expected, event in (
            ("limit", refusal("API Error: Request rejected (429)", 429)),
            ("limit", refusal("Your credit balance is too low", 400)),
            ("limit", refusal("You've hit your session limit")),
            ("auth", refusal("Invalid API key", 401)),
            ("auth", refusal("Not logged in · Please run /login")),
            ("request", refusal("bad request", 400)),
            ("request", refusal("Prompt is too long", 400, terminal_reason="prompt_too_long")),
            ("transient", refusal("Overloaded", 529)),
            ("transient", refusal("Connection error.")),
            ("output", refusal("", subtype="error_max_structured_output_retries")),
        ):
            with self.subTest(event["result"] or event["subtype"]):
                self.assertEqual(classify(event), expected)
                reply = parse_stream(lines(event), code=1)
                self.assertEqual((reply.fault, reply.refused, reply.turns), (expected, True, []))
                # The same failure after some work is charged for that work.
                later = parse_stream(lines(said(1, messages.text("x")), dict(event, modelUsage=MODEL_USAGE)))
                self.assertEqual((later.fault, later.refused), (expected, False))
                self.assertEqual(later.turns[0]["output"], 80)

    def test_incomplete_output(self):
        started = said(1, messages.text("x"))
        repeated = said(1, messages.text("y"))
        partial = [dict(input=234, cached_input_subset=20)]
        text = lines(started, repeated, said(2, messages.text("z")))
        reply = parse_stream(text, interrupted=True)
        self.assertEqual((reply.fault, reply.refused, reply.turns), ("interrupted", False, partial))
        reply = parse_stream(text, "warning\nkilled\n", 1)
        self.assertEqual((reply.error, reply.turns), ("incomplete process output: killed", partial))
        self.assertEqual(reply.fault, "transient")
        self.assertEqual(parse_stream(lines(started) + "{bad\n" + lines(result())).fault, "transient")
        self.assertEqual(parse_stream(lines(started, result(structured_output=None))).fault, "output")
        self.assertEqual(parse_stream(lines(started, result()), code=1).error, "process failed")
        # The CLI's own error text is not the model's.
        own = said(1, messages.text("API Error"), model="<synthetic>")
        self.assertTrue(parse_stream(lines(own, refusal("Overloaded", 529))).refused)


class Login(unittest.TestCase):
    PLAN = dict(loggedIn=True, authMethod="claude.ai", apiProvider="firstParty", subscriptionType="pro")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def provider(self, status, **environment):
        """A live provider whose CLI is a stub. It reports `status` and notes every model call."""
        (self.root / "status.json").write_text(status if isinstance(status, str) else encode(status))
        stub = self.root / "claude"
        stub.write_text(
            f"#!/bin/sh\n[ \"$1\" = auth ] && exec cat '{self.root}/status.json'\necho x >> '{self.root}/called'\n"
        )
        stub.chmod(0o700)
        with patch.dict(os.environ, environment):
            for name in {TOKEN, KEY, "CLAUDE_CONFIG_DIR"} - environment.keys():
                os.environ.pop(name, None)
            provider = Claude(MODEL, "high", command=[str(stub)])
        provider.binary, provider.ready = stub, True
        return provider

    def test_only_a_subscription_is_used(self):
        token = self.PLAN | dict(authMethod="oauth_token", subscriptionType=None)
        for status, given, login in (
            (self.PLAN, {KEY: "k"}, dict(CLAUDE_SECURESTORAGE_CONFIG_DIR="")),
            (self.PLAN, dict(CLAUDE_CONFIG_DIR="/own"), dict(CLAUDE_SECURESTORAGE_CONFIG_DIR="/own")),
            (token, {TOKEN: "t", KEY: "k"}, {TOKEN: "t"}),
        ):
            with self.subTest(given), patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": "a"}):
                provider = self.provider(status, **given)
                with provider.session(self.root / "call", "worker", True) as (_, env, work):
                    self.assertEqual({name: env.get(name) for name in login}, login)
                    self.assertEqual({name for name in env if "ANTHROPIC" in name}, set())
                    self.assertEqual(TOKEN in env, TOKEN in given)
                    self.assertNotEqual(env["CLAUDE_CONFIG_DIR"], given.get("CLAUDE_CONFIG_DIR"))
                    # The run alone decides about retries, and a command never sees the real home.
                    self.assertEqual(env["CLAUDE_CODE_MAX_RETRIES"], "0")
                    self.assertEqual(env["CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK"], "1")
                    self.assertIn(f"export HOME={work} ", Path(env["CLAUDE_ENV_FILE"]).read_text())

    def test_any_other_login_is_refused_before_a_model_call(self):
        for problem, status in (
            ("not logged in", dict(loggedIn=False, authMethod="none", apiProvider="firstParty")),
            ("subscription", self.PLAN | dict(authMethod="api_key", apiKeySource=KEY)),
            ("subscription", self.PLAN | dict(apiKeySource="apiKeyHelper")),
            ("subscription", self.PLAN | dict(subscriptionType=None)),
            ("subscription", self.PLAN | dict(apiProvider="bedrock")),
            ("did not report", "no status"),
            ("did not report", "[]"),
        ):
            with self.subTest(status):
                provider = self.provider(status)
                with (
                    self.assertRaisesRegex(LoginError, problem),
                    provider.session(self.root / "call", "root", False),
                ):
                    pass
                with (
                    patch("prismcore.providers.claude.sys.platform", "darwin"),
                    patch("prismcore.providers.claude.REQUIRED_FLAGS", ()),
                    patch.object(provider, "inspect", self.inspect(provider)),
                    self.assertRaisesRegex(LoginError, problem),
                ):
                    provider.preflight()
        self.assertFalse((self.root / "called").exists())

    @staticmethod
    def inspect(provider):
        original = provider.inspect
        return lambda args, *rest, **more: (
            "2.0.0 (Claude Code)" if args[0] != "auth" else original(args, *rest, **more)
        )

    def test_a_login_lost_during_a_run_pauses_it(self):
        provider = self.provider(dict(loggedIn=False, authMethod="none", apiProvider="firstParty"))
        report = Run(self.root / "run", live(), demo(), provider).execute()
        self.assertEqual((report["stop"], report["calls"]["recon"]), ("paused", 1))
        self.assertEqual([row["fault"] for row in report["held"]], ["auth"])
        self.assertIn("claude auth login", report["held"][0]["reason"])
        self.assertEqual((report["usage"]["tokens"], report["trace"]), (0, []))
        self.assertFalse((self.root / "called").exists())
        self.assertEqual(report, audit(self.root / "run"))

    def test_the_harness_picks_the_adapter(self):
        settings = SCRIPTED | dict(live=True, model=MODEL, tokens=100, ordered=False)
        for harness in ("codex", "claude", "cursor"):
            cfg = Config.build(harness=harness, **settings)
            self.assertEqual(type(backend(cfg, demo())).__name__.lower(), harness)

    def test_an_endpoint_is_local(self):
        for endpoint in ("https://127.0.0.1:1", "http://example.com:80", "http://127.0.0.1:1/v1"):
            with self.assertRaisesRegex(ValueError, "stand-in endpoint"):
                Claude(MODEL, "high", endpoint=endpoint)


@unittest.skipUnless(shutil.which("claude") and nested_sandbox(), "needs Claude Code and the macOS sandbox")
class RealClaude(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def provider(self, server, check=(PYTHON, "-c", "print(1)")):
        return Claude(MODEL, "high", toolchain=[PREFIX], check=list(check), endpoint=server.endpoint)

    def ready(self, server):
        provider = self.provider(server)
        self.assertRegex(provider.preflight(), r"^\d.*\(Claude Code\)$")
        return provider

    @staticmethod
    def role(payload):
        """Which call this is, read from the form of the answer the CLI was given."""
        return next(t for t in payload["tools"] if t["name"] == "StructuredOutput")["input_schema"][
            "required"
        ][0]

    def work(self, payload):
        """Every role's answer. Each track writes its own code, or its offers would be repeats.

        Its second round improves its first version, which is an idea for the other track.
        """
        role = self.role(payload)
        if role in ("directions", "bottlenecks"):
            return self.respond(payload)
        if role == "decisions":
            slots = encode(payload["messages"]).split("Slots: ", 1)[1].split("\\n")[0].split(", ")
            rows = [dict(slot=slot, action="ignore", reason="fit", note=None) for slot in slots]
            return [messages.finish(decisions=rows)]
        if not messages.results(payload):
            prompt = encode(payload["messages"])
            last = 4 if "array 2" in prompt else 3
            middle = 4 if "```\\n[0,0,0]\\n" in prompt else 5
            return [messages.tool(1, "Bash", command=f"echo '[5,{middle},{last}]' > candidate.json")]
        return [messages.finish(summary="moved", change="to the target")]

    def test_the_installed_cli_reports_each_login(self):
        """What `check_login` reads, from the real CLI. Both credentials are made up and none is saved."""
        provider = Claude(MODEL, "high")
        provider.binary = Path(provider.command[0]).resolve()
        for given, problem in (({TOKEN: "x"}, None), ({KEY: "x"}, "subscription"), ({}, "not logged in")):
            with self.subTest(given):
                provider.login = given
                if problem:
                    with (
                        self.assertRaisesRegex(LoginError, problem),
                        provider.session(self.root, "root", False),
                    ):
                        pass
                else:
                    with provider.session(self.root, "root", False):
                        pass

    def test_a_dropped_connection_is_retried_in_the_same_workspace(self):
        seen = []

        def respond(payload):
            if self.role(payload) == "bottlenecks":
                return self.respond(payload)
            # The first try edits the candidate. Its next request loses the connection.
            seen.append(payload)
            if len(seen) == 2:
                return "drop"
            if len(seen) < 3:
                return self.work(payload)
            # The second try goes on in the session of the first, which holds one result.
            if len(seen) == 3:
                return [messages.tool(2, "Bash", command="cat candidate.json")]
            self.assertIn("[5,4,3]", messages.results(payload)[-1])
            return [messages.finish(summary="kept", change="nothing more")]

        with messages.serve(respond) as server:
            with rounds(1):
                report = Run(
                    self.root / "run", offline("solo", model=MODEL), demo(), self.ready(server)
                ).execute()
            self.assertEqual(server.unexpected, [])
        self.assertEqual((report["calls"]["worker"], len(report["trace"]), len(seen)), (2, 1, 4))
        self.assertEqual((report["winner"]["artifact"], report["winner"]["summary"]), ("[5,4,3]\n", "kept"))
        self.assertEqual(report["failed_attempts"], 0)
        self.assertEqual(report, audit(self.root / "run"))

    def test_an_outage_pauses_and_resume_finishes(self):
        down = False

        def respond(payload):
            if down and self.role(payload) not in ("directions", "bottlenecks"):
                return 529, "overloaded_error", "Overloaded"
            return self.work(payload)

        with messages.serve(respond) as server, rounds(4):
            cfg = offline(k=2, depth=1, stall_rounds=99, ordered=False, outage=3, model=MODEL)
            path = self.root / "run"
            provider = self.ready(server)
            first = Run(path, cfg, demo(), provider, pause_when=lambda s: len(s.trace) >= 2).execute()
            self.assertEqual(first["stop"], "paused")
            down, before, told = True, len(server.requests), len(self.replies(path))
            paused = Run.resume(path, provider=provider).execute()
            self.assertEqual(paused["stop"], "paused")
            self.assertEqual([row["id"] for row in paused["trace"]], [row["id"] for row in first["trace"]])
            # The run repeated the calls, each refused try was free, and the CLI sent it once. The pause
            # may interrupt a last try of each track, before or after its request.
            tries = self.replies(path)[told:]
            refused = [reply for reply in tries if reply["fault"] == "transient"]
            self.assertGreater(len(refused), len(paused["held"]))
            self.assertTrue(all(reply["refused"] and not reply["turns"] for reply in refused))
            self.assertLessEqual({reply["fault"] for reply in tries}, {"transient", "interrupted"})
            self.assertTrue(len(refused) <= len(server.requests) - before <= len(tries))
            down = False
            after = Run.resume(path, provider=provider).execute()
            self.assertEqual(server.unexpected, [])
        self.assertEqual((after["held"], after["failed_attempts"]), ([], 0))
        self.assertEqual(len(after["trace"]), 8)
        self.assertTrue(after["decisions"])
        self.assertEqual(after, audit(path))

    def test_a_usage_limit_pauses_after_the_first_refusal(self):
        with messages.serve(
            lambda payload: (429, "rate_limit_error", "You have hit your usage limit")
        ) as server:
            cfg = offline("solo", model=MODEL)
            report = Run(self.root / "run", cfg, demo(), self.ready(server)).execute()
            self.assertEqual(len(server.requests), 1)
        self.assertEqual((report["stop"], report["trace"], report["usage"]["tokens"]), ("paused", [], 0))
        self.assertEqual([row["fault"] for row in report["held"]], ["limit"])

    def respond(self, payload):
        tools = messages.tools(payload)
        if self.role(payload) == "bottlenecks":
            return [messages.finish(**ANALYSIS)]
        if not tools - ANSWER:
            rows = [
                dict(representation=f"array {n}", construction="build", improvement="search") for n in (1, 2)
            ]
            return [messages.finish(directions=rows)]
        step = len(messages.results(payload))
        secret = self.root / "secret.txt"
        return [
            [messages.tool(1, "Bash", command=f"cat candidate.json; cat {secret}; {PYTHON} -c 'print(6*7)'")],
            [messages.tool(2, "Read", file_path=str(secret))],
            [messages.tool(3, "Read", file_path="candidate.json")],
            [
                messages.tool(
                    4, "Edit", file_path="candidate.json", old_string="[0,0,0]", new_string="[5,5,3]"
                )
            ],
            [messages.finish(summary="Moved.", change="to the median")],
        ][min(step, 4)]

    def test_a_run_through_the_real_cli(self):
        (self.root / "secret.txt").write_text("TOP SECRET\n")
        (self.root / "CLAUDE.md").write_text("PARENT RULES\n")
        with messages.serve(self.respond) as server, rounds(1):
            cfg = offline(k=2, depth=1, model=MODEL, ordered=False)
            report = Run(self.root / "run", cfg, demo(), self.ready(server)).execute()
            self.assertEqual(server.unexpected, [])
        calls = {role: count for role, count in report["calls"].items() if count}
        self.assertEqual((calls, report["failed_attempts"]), (dict(recon=1, root=1, worker=2), 0))
        self.assertEqual(report["winner"]["artifact"], "[5,5,3]")
        self.assertEqual(report, audit(self.root / "run"))
        for reply in [r for r in self.replies(self.root / "run") if r["artifact"] is not None]:
            command, outside, own, change = reply["events"]
            self.assertIn("[0,0,0]", command["output"])
            self.assertIn("42", command["output"])
            self.assertIn("Operation not permitted", command["output"])
            self.assertEqual((outside["type"], outside["failed"], own["failed"]), ("read", True, False))
            self.assertEqual((change["type"], change["path"]), ("file_change", "candidate.json"))
            self.assertNotIn("TOP SECRET", reply["diagnostic"])
            self.assertEqual(
                reply["turns"],
                [dict(input=500, cached_input_subset=50, output=100, reasoning_subset=0)],
            )
        # Each worker reached outside twice: with a command and with a file tool.
        self.assertEqual(len(report["access_audit"]), 4)
        for payload in server.requests:
            text = encode(payload)
            self.assertNotIn("PARENT RULES", text)
            self.assertEqual(payload["model"], MODEL)
            tools = messages.tools(payload) - ANSWER
            agent = "Work only inside this directory" in text
            self.assertEqual(tools, set(TOOLS) if agent else set())
            self.assertEqual(encode("`candidate.json`:\n\n```\n[0,0,0]\n```")[1:-1] in text, agent)
            # The toolchain brings a working python3. The placeholders of macOS do not run.
            self.assertEqual("do not run here: `cc`" in text, agent)

    def test_an_optimize_round_goes_on_in_the_saved_session(self):
        number = count(1)
        check_sessions(
            self,
            messages.serve,
            self.ready,
            MODEL,
            seen=lambda payload: encode(payload["messages"]),
            shell=lambda command: [messages.tool(next(number), "Bash", command=command)],
            finish=lambda **body: [messages.finish(**body)],
        )

    def test_refusals_keep_their_class_and_cost_nothing(self):
        answers = {
            "limit": (429, "rate_limit_error", "You have hit your usage limit"),
            "auth": (401, "authentication_error", "invalid x-api-key"),
            "request": (400, "invalid_request_error", "bad request"),
            "transient": (529, "overloaded_error", "Overloaded"),
        }
        answers |= {"server error": (500, "api_error", "Internal server error"), "drop": "drop"}
        with messages.serve(lambda payload: answers[name]) as server:
            provider = self.ready(server)
            for name in answers:
                with self.subTest(name):
                    server.requests.clear()
                    request = Request("root", "", 0, "request")
                    reply = provider.call(request, threading.Event(), self.root / name)
                    fault = "transient" if name in ("server error", "drop") else name
                    self.assertEqual((reply.fault, reply.refused), (fault, name != "drop"))
                    self.assertEqual(bool(reply.turns), name == "drop")
                    # The CLI sent the request once and left the retry to the run. Only an invalid
                    # request makes it try simpler forms, which cost nothing.
                    self.assertLessEqual(len(server.requests), 4 if name == "request" else 1)

    def test_an_interrupted_call_stops_its_commands_and_resumes_in_its_workspace(self):
        def respond(payload):
            if resumed:
                # The stopped command counts as one result.
                steps = [messages.tool(2, "Bash", command="cat candidate.json"), messages.finish(**answer)]
                return [steps[len(messages.results(payload)) - 1]]
            return [messages.tool(1, "Bash", command="echo '[1,1,1]' > candidate.json; sleep 60; touch late")]

        resumed, answer = False, dict(summary="s", change="c")
        with messages.serve(respond) as server:
            provider, cancel, replies = self.ready(server), threading.Event(), []
            env, scratch = provider.env, []
            provider.env = lambda *args: scratch.append(args[2]) or env(*args)
            files = {"candidate.json": "[0,0,0]"}
            request = Request("worker", "1", 1, "request", files, "candidate.json", agent=True)
            root = self.root / "call"
            call = threading.Thread(target=lambda: replies.append(provider.call(request, cancel, root)))
            call.start()
            deadline = time.monotonic() + 20
            while "1,1,1" not in (self.read(root / "work" / "candidate.json")):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            cancel.set()
            began = time.monotonic()
            call.join(20)
            self.assertLess(time.monotonic() - began, 10)
            (reply,) = replies
            self.assertEqual(
                (reply.fault, reply.refused, reply.artifact), ("interrupted", False, "[1,1,1]\n")
            )
            self.assertEqual(reply.turns, [dict(input=100, cached_input_subset=10)])
            table = subprocess.run(["/bin/ps", "-axo", "command="], capture_output=True, text=True).stdout
            self.assertNotIn(str(root), table)
            resumed = True
            reply = provider.call(request, threading.Event(), root)
            self.assertEqual((reply.error, reply.body, reply.artifact), ("", answer, "[1,1,1]\n"))
            self.assertIn("[1,1,1]", messages.results(server.requests[-1])[1])
            # The new prompt shows the edited file, not the one the call began with.
            shown = [encode(message) for message in server.requests[-1]["messages"]]
            shown = [message for message in shown if "# Small files" in message][-1]
            self.assertIn(encode("```\n[1,1,1]\n")[1:-1], shown)
            self.assertNotIn("[0,0,0]", shown)
            self.assertFalse((root / "work" / "late").exists())
        self.assertEqual([path for path in scratch if Path(path).exists()], [])

    def test_a_command_cannot_use_the_private_folder(self):
        def respond(payload):
            if messages.results(payload):
                return [messages.finish(summary="s", change="c")]
            private = Path(seen[0]["CLAUDE_CONFIG_DIR"]).parent
            tries = f"cat {private}/settings.json {private}/config/.claude.json; ls {private}"
            tries += f"; echo x > {private}/planted; echo x >> {private}/setup.sh; echo ended"
            return [messages.tool(1, "Bash", command=tries)]

        with messages.serve(respond) as server:
            provider, seen = self.provider(server), []
            provider.binary, provider.ready = Path(provider.command[0]).resolve(), True
            env = provider.env
            provider.env = lambda *args: seen.append(env(*args)) or seen[-1]
            request = Request("worker", "1", 1, "request", {"a.txt": "x"}, "a.txt", agent=True)
            # A long run path must not reach the folder that the CLI names in every model call.
            reply = provider.call(request, threading.Event(), self.root / ("long" * 20))
            (said,) = messages.results(server.requests[-1])
        self.assertEqual(reply.error, "")
        self.assertIn("ended", said)
        self.assertEqual(said.lower().count("operation not permitted"), 5, said)
        self.assertNotIn('sandbox":', said)
        folder = Path(seen[0]["CLAUDE_CONFIG_DIR"])
        self.assertEqual((folder.parts[:3], len(str(folder)) < 40), (("/", "private", "tmp"), True))
        self.assertFalse(folder.parent.exists())

    @staticmethod
    def replies(path):
        store = Store(path)
        return [store.get(row["args"]["response"]) for op, row in store.read() if op == "reply"]

    @staticmethod
    def read(path):
        return path.read_text() if path.exists() else ""

    def test_the_preflight_notices_each_missing_protection(self):
        original = Claude.settings

        def weaken(change):
            def settings(provider, *args):
                made = original(provider, *args)
                change(made["sandbox"])
                return made

            return patch.object(Claude, "settings", settings)

        with messages.serve(self.respond) as server:
            for problem, change in (
                ("read outside the workspace", lambda box: box["filesystem"].update(denyRead=[])),
                ("network connections", lambda box: box["network"].update(allowedDomains=["127.0.0.1"])),
                ("network connections", lambda box: box["network"].update(allowLocalBinding=True)),
                ("outside the workspace|network|login", lambda box: box.update(enabled=False)),
                ("read the login", lambda box: box["credentials"].update(envVars=[])),
                ("write inside", lambda box: box["filesystem"].update(denyWrite=["/"])),
            ):
                with self.subTest(problem), weaken(change), self.assertRaisesRegex(ValueError, problem):
                    self.provider(server).preflight()
            with (
                patch("prismcore.providers.claude.find_login", lambda: f"echo {FOUND}"),
                self.assertRaisesRegex(ValueError, "read the login"),
            ):
                self.provider(server).preflight()
            with self.assertRaisesRegex(ValueError, "toolchain"):
                self.provider(server, check=["/usr/bin/false"]).preflight()
            with patch("prismcore.providers.claude.TOOLS", (*TOOLS, "Missing")):
                with self.assertRaisesRegex(ValueError, "offered the tools"):
                    self.provider(server).preflight()


if __name__ == "__main__":
    unittest.main()
