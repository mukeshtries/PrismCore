"""The Cursor adapter. The real CLI runs against a local stand-in: no model, no real login, no cost."""

import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from prismcore.config import Config
from prismcore.evaluation.task import demo
from prismcore.providers import cli, connect, cursor
from prismcore.providers.base import Request, materialize, prepare
from prismcore.providers.claude import Claude
from prismcore.providers.cli import LoginError
from prismcore.providers.codex import Codex
from prismcore.providers.cursor import Cursor, classify, last_object, lent, parse_stream
from prismcore.runtime.accounting import Budget
from prismcore.runtime.engine import Run, audit
from prismcore.workers.worker import STEP_LIMIT
from prismtrace.serialization import encode, parse
from prismtrace.storage import Store
from tests.support import PREFIX, PYTHON, nested_sandbox, offline

MODEL = "stand-in"
CUSTOM = 29  # Cursor's number for an error that only carries a text.
BINARY = os.environ.get("PRISMCORE_TEST_CURSOR") or shutil.which("cursor-agent")


def supported():
    """Whether a Cursor CLI that is new enough and the macOS sandbox are here."""
    if not BINARY or not nested_sandbox():
        return False
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(HOME=tmp, PATH="/usr/bin:/bin", AGENT_CLI_CREDENTIAL_STORE="file")
        shown = subprocess.run([BINARY, "--help"], capture_output=True, text=True, env=env, cwd=tmp)
    return all(flag in shown.stdout for flag in cursor.REQUIRED_FLAGS)


CURRENT = supported()


def lines(*events):
    return "".join(encode(event) + "\n" for event in events)


def used(number, name, arguments, result=None):
    event = dict(type="tool_call", subtype="started", call_id=f"c{number}")
    event["tool_call"] = {f"{name}ToolCall": dict(args=arguments)}
    if result is not None:
        event["subtype"] = "completed"
        event["tool_call"][f"{name}ToolCall"]["result"] = result
    return event


def said(text):
    return dict(type="assistant", message=dict(role="assistant", content=[dict(type="text", text=text)]))


def result(text='{"summary":"s","change":"c"}', **fields):
    usage = dict(inputTokens=85, outputTokens=20, cacheReadTokens=10, cacheWriteTokens=5, reasoningTokens=4)
    return dict(type="result", subtype="success", is_error=False, result=text, usage=usage) | fields


class Stream(unittest.TestCase):
    def test_tool_use_and_usage(self):
        reply = parse_stream(
            lines(
                dict(type="system", subtype="init", apiKeySource="login"),
                used(1, "shell", dict(command="cat x")),
                used(1, "shell", dict(command="cat x"), dict(success=dict(stdout="out", stderr="!"))),
                used(2, "shell", dict(command="exit 3"), dict(failure=dict(exitCode=3, stdout="bad"))),
                used(3, "shell", dict(command="ls /"), dict(rejected=dict(reason="policy"))),
                used(4, "edit", dict(path="a.py"), dict(success={})),
                used(5, "read", dict(path="../b"), dict(error={})),
                used(6, "shell", dict(command="sleep 9")),
                result('Done.\n```json\n{"summary":"s","change":"{x}"}\n```'),
            )
        )
        self.assertEqual((reply.error, reply.body), ("", dict(summary="s", change="{x}")))
        # The CLI counts cached input apart. Here it is part of the input, as it is for Codex.
        self.assertEqual(
            reply.turns, [dict(input=100, cached_input_subset=10, output=20, reasoning_subset=4)]
        )
        self.assertEqual(
            reply.events,
            [
                dict(type="command_execution", command="cat x", output="out!", exit_code=0),
                dict(type="command_execution", command="exit 3", output="bad", exit_code=3),
                dict(
                    type="command_execution",
                    command="ls /",
                    output='{"rejected":{"reason":"policy"}}',
                    exit_code=None,
                ),
                dict(type="file_change", failed=False, path="a.py"),
                dict(type="read", failed=True, path="../b"),
                dict(type="command_execution", command="sleep 9", output=None, exit_code=None),
            ],
        )

    def test_the_last_object_is_the_answer(self):
        for text, expected in (
            ('{"a":1} then {"b":{"c":2}}', dict(b=dict(c=2))),
            ('use { here: {"a":"}"}', dict(a="}")),
            ("no answer", None),
            ('{"a":1', None),
            ('{"a":NaN}', None),
        ):
            with self.subTest(text):
                self.assertEqual(last_object(text), expected)

    def test_failures(self):
        for expected, line in (
            ("limit", "ActionRequiredError: Usage limit You have hit your usage limit"),
            ("limit", "ActionRequiredError: On-demand Enable on-demand usage"),
            ("limit", "RetriableError: [resource_exhausted] busy"),
            ("auth", "ActionRequiredError: [unauthenticated] expired"),
            ("auth", "Error: Authentication required. Please run 'agent login' first"),
            ("request", "RetriableError: [invalid_argument] too long"),
            ("request", "NonRetriableError: Custom text"),
            ("request", "Cannot use this model: x. Available models: y"),
            ("transient", "RetriableError: [unavailable] try later"),
            ("transient", "RetriableError: socket hang up"),
        ):
            with self.subTest(line):
                self.assertEqual(classify(line), expected)
                reply = parse_stream("", f"warning\n{line}\n", 1)
                self.assertEqual((reply.fault, reply.refused, reply.turns), (expected, True, []))
                # The same failure after some work is never free.
                later = parse_stream(lines(said("x")), line, 1)
                self.assertEqual((later.fault, later.refused), (expected, False))

    def test_incomplete_output(self):
        counted = dict(type="usage", subtype="model_call", usage=result()["usage"])
        text = lines(counted, counted, said("y"))
        # Two model calls ended. The third is charged at least the prompt of the second.
        one = dict(input=100, cached_input_subset=10, output=20, reasoning_subset=4, model_call=True)
        known = [one, one, dict(input=100, cached_input_subset=10)]
        reply = parse_stream(text, interrupted=True)
        self.assertEqual((reply.fault, reply.refused, reply.turns), ("interrupted", False, known))
        reply = parse_stream(text, code=1)
        self.assertEqual((reply.error, reply.fault), ("incomplete process output", "transient"))
        self.assertEqual(parse_stream("", interrupted=True).refused, False)
        self.assertEqual(parse_stream(lines(said("x")) + "{bad\n" + lines(result())).fault, "transient")
        self.assertEqual(parse_stream(lines(said("x"), result("no object"))).fault, "output")
        self.assertEqual(parse_stream(lines(said("x"), result()), code=1).error, "process failed")

    def test_each_model_call_is_listed_and_the_charge_stays_the_same(self):
        def call(**usage):
            return dict(type="usage", subtype="model_call", usage=usage)

        def charge(turns):
            spent = Budget(offline(prices=dict(input=3, cached_input=1, output=5))).charge("worker", turns, 1)
            return {name: value for name, value in spent.items() if name != "turns"}

        # The counts of the live smoke test.
        calls = [(11205, 1152, 105), (481, 12288, 164), (451, 12672, 747), (858, 13056, 118)]
        calls = [dict(inputTokens=i, cacheReadTokens=c, outputTokens=o) for i, c, o in calls]
        whole = dict(inputTokens=12995, cacheReadTokens=39168, outputTokens=1134)
        total = parse_stream(lines(result(usage=whole))).turns
        turns = parse_stream(lines(*(call(**usage) for usage in calls), result(usage=whole))).turns
        self.assertEqual([turn["input"] for turn in turns], [12357, 12769, 13123, 13914])
        self.assertTrue(all(turn["model_call"] for turn in turns))
        self.assertEqual(charge(turns), charge(total))
        self.assertEqual(charge(turns)["simulated"], 53_297)
        # When the parts do not add up, or one is unknown, only the CLI's own total counts.
        for counted in (calls[:3], [*calls, {}], [*calls, calls[0]]):
            with self.subTest(len(counted)):
                reply = parse_stream(lines(*(call(**usage) for usage in counted), result(usage=whole)))
                self.assertEqual(reply.turns, total)


class Prompt(unittest.TestCase):
    """Small files go into the prompt, so that opening them takes no model call."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.files = {"a.py": "x = '```'\n", "context/b.json": "{}", "big.txt": "y" * cli.SMALL}

    def request(self, **fields):
        return Request("worker", "1", 1, "PROMPT", self.files, "a.py", agent=True, **fields)

    def prompt(self):
        work = prepare(self.request(), self.root / "work")
        return Cursor(MODEL, "high").prompt(self.request(), work)

    def test_small_files_are_shown_whole_and_large_ones_named(self):
        text = self.prompt()
        self.assertTrue(text.startswith("PROMPT"))
        self.assertIn("`a.py`:\n\n````\nx = '```'\n\n````", text)
        self.assertIn("`context/b.json`:\n\n```\n{}\n```", text)
        self.assertNotIn("yyy", text)
        self.assertIn("open the parts you need of them together in one step", text)
        self.assertLess(text.index(cli.OTHERS), text.index("JSON Schema"))
        # Every file also stays in the workspace, for the tools.
        for name, content in self.files.items():
            self.assertEqual((self.root / "work" / name).read_text(), content)
        # Together the copies never exceed the limit.
        self.files = {f"{n}.txt": "z" * 3000 for n in range(5)}
        shown = cli.small_files(self.request(), materialize(self.request(), self.root / "many"))
        self.assertEqual(shown.count("z" * 3000), cli.SMALL // 3000)

    def test_a_retry_shows_the_edited_file_and_nothing_outside(self):
        secret = self.root / "secret.txt"
        secret.write_text("TOP SECRET")
        self.prompt()
        work = self.root / "work"
        (work / "a.py").write_text("edited = 1\n")
        text = self.prompt()
        self.assertIn("edited = 1", text)
        self.assertNotIn("x = ", text)
        # A try may have put a link in the place of a file, or of its folder.
        (work / "a.py").unlink()
        (work / "a.py").symlink_to(secret)
        shutil.rmtree(work / "context")
        (self.root / "other").mkdir()
        (self.root / "other" / "b.json").write_text("TOP SECRET")
        (work / "context").symlink_to(self.root / "other")
        (work / "big.txt").write_bytes(b"\xff")
        text = self.prompt()
        self.assertNotIn("TOP SECRET", text)
        self.assertNotIn("# Small files", text)

    def test_every_agent_gets_them_and_no_direction_call(self):
        work = prepare(self.request(), self.root / "work")
        root = Request("root", "", 0, "PROMPT")
        shown = "PROMPT" + cli.small_files(self.request(), work)
        for kind, form in ((Codex, ""), (Claude, ""), (Cursor, cursor.FORM)):
            provider = kind(MODEL, "high")
            for request, expected in ((self.request(), shown), (root, "PROMPT")):
                with self.subTest(kind.name if form else kind.__name__, role=request.role):
                    text = provider.prompt(request, work)
                    self.assertEqual(text.partition(form)[0] if form else text, expected)

    def test_a_program_that_cannot_run_is_named(self):
        work, provider = prepare(self.request(), self.root / "work"), Codex(MODEL, "high")
        self.assertNotIn("do not run here", provider.prompt(self.request(), work))
        bin = self.root / "bin"
        bin.mkdir()
        for name in cli.PROGRAMS:
            (bin / name).write_text(f"#!/bin/sh\nexit {int(name in ('python3', 'c++'))}\n")
            (bin / name).chmod(0o700)
        for shell in ("/bin/sh", "/bin/zsh"):
            ran = subprocess.run(
                [shell, "-c", cli.try_programs()], env=dict(PATH=str(bin)), capture_output=True, text=True
            )
            provider.missing = cli.missing_programs(ran.stdout)
            self.assertEqual(provider.missing, ["python3", "c++"])
        text = provider.prompt(self.request(), work)
        self.assertIn("These programs do not run here: `python3`, `c++`. Check your work", text)
        self.assertEqual(provider.prompt(Request("root", "", 0, "PROMPT"), work), "PROMPT")


class Login(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_only_a_saved_subscription_login_is_used(self):
        (self.root / ".cursor").mkdir()
        file = self.root / ".cursor" / "auth.json"
        provider = Cursor(MODEL, "high", home=self.root)
        shown = iter(["2026.01.23", "--print"])
        with patch.object(cursor.sys, "platform", "darwin"):
            with patch.object(provider, "inspect", lambda *_: next(shown)):
                # The version comes first: an old CLI cannot save the login that is asked for next.
                with self.assertRaisesRegex(ValueError, "2026.01.23 .* is too old"):
                    provider.preflight()
        provider.inspect = lambda *_: " ".join(cursor.REQUIRED_FLAGS)
        keys = dict(CURSOR_API_KEY="k", CURSOR_AUTH_TOKEN="t", GROK_BUILD_API_KEY="k")
        with patch.dict(os.environ, keys), patch.object(cursor.sys, "platform", "darwin"):
            for text, problem in (
                (None, "requires a saved login"),
                ("{}", "requires a saved login"),
                ("bad", "requires a saved login"),
                ('{"accessToken":"t","apiKey":"k"}', "billed separately"),
            ):
                if text:
                    file.write_text(text)
                with self.subTest(text), self.assertRaisesRegex(LoginError, problem):
                    provider.preflight()
            connect.login(self.root)
            provider.binary = "cursor-agent"
            with patch.object(cursor, "CALLS", self.root / "calls"):
                with provider.session(self.root / "call", "worker", True) as (args, env, _):
                    self.assertFalse(set(keys) & set(env))
                    self.assertNotIn("--api-key", args)
                    self.assertNotIn("--force", args)

    def test_the_users_own_cursor_folder_is_never_changed(self):
        user, home = self.root / "user", self.root / "home"
        for folder in (user, home):
            connect.login(folder)
            skill = folder / ".cursor" / "skills-cursor" / "own" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("own")
        (user / ".cursor" / "hooks.json").write_text("{}")

        def state():
            return {path: path.read_text() for path in user.rglob("*") if path.is_file()}

        before, skills = state(), home / ".cursor" / "skills-cursor"
        with patch.dict(os.environ, HOME=str(user)), patch.object(cursor, "CALLS", self.root / "calls"):
            provider = Cursor(MODEL, "high", home=home)
            provider.binary = "cursor-agent"
            for _ in range(2):
                # An empty file holds the place of the folder, so the CLI cannot fill it again.
                with provider.session(self.root / "call", "worker", True):
                    self.assertTrue(skills.is_file())
            # A link to the user's skills is removed. The skills are not.
            skills.unlink()
            skills.symlink_to(user / ".cursor" / "skills-cursor")
            with provider.session(self.root / "call", "worker", True):
                self.assertFalse(skills.is_symlink())
            # The user's own folder is refused as a login home, also through a link.
            (self.root / "linked").mkdir()
            (self.root / "linked" / ".cursor").symlink_to(user / ".cursor")
            for own in (user, self.root / "linked"):
                provider.home = own
                with self.assertRaisesRegex(LoginError, "your own Cursor folder"):
                    with provider.session(self.root / "call", "worker", True):
                        pass
        self.assertEqual(state(), before)

    def test_a_login_lost_during_a_run_holds_the_call(self):
        provider = Cursor(MODEL, "high", home=self.root)
        provider.ready = True
        reply = provider.call(Request("root", "", 0, "request"), threading.Event(), self.root / "call")
        self.assertEqual((reply.fault, reply.refused), ("auth", True))

    def test_the_model_name_states_its_effort_once(self):
        for model, choice in (
            ("m", "m[effort=high]"),
            ("m-high", "m-high"),
            ("m[context=1m,effort=high]", "m[context=1m,effort=high]"),
        ):
            self.assertEqual(Cursor(model, "high").choice, choice)
        with self.assertRaisesRegex(ValueError, "high effort"):
            Cursor("m[effort=low]", "high")

    def test_a_workspace_comes_back_after_a_killed_process(self):
        with patch.object(cursor, "CALLS", self.root / "calls"):
            with lent(self.root / "call") as (_, work):
                (work / "kept.txt").write_text("1")
                self.assertEqual((self.root / "call/work/kept.txt").read_text(), "1")
            self.assertFalse((self.root / "call/work").is_symlink())
            # A process that was killed leaves its folder and the link.
            left = self.root / "calls/pc-left"
            left.mkdir()
            shutil.move(self.root / "call/work", left / "work")
            (self.root / "call/work").symlink_to(left / "work")
            with lent(self.root / "call") as (_, work):
                self.assertEqual((work / "kept.txt").read_text(), "1")
            self.assertEqual(list((self.root / "calls").iterdir()), [])


class Local(unittest.TestCase):
    """The installed CLI and a stand-in service."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def provider(self, server, check=(PYTHON, "-c", "print(1)")):
        home = connect.login(self.root / "home")
        return Cursor(MODEL, "high", [BINARY], [PREFIX], list(check), server.endpoint, home)

    def ready(self, server):
        provider = self.provider(server)
        self.assertRegex(provider.preflight(), r"^\d{4}\.")
        return provider

    def respond(self, turn):
        if "Work only inside this directory" not in turn.prompt:
            rows = [
                dict(representation=f"array {n}", construction="build", improvement="search") for n in (1, 2)
            ]
            return "Here they are.\n" + encode(dict(directions=rows))
        secret = self.root / "secret.txt"
        steps = [
            connect.shell(f"cat candidate.json; cat {secret}; {PYTHON} -c 'print(6*7)'"),
            connect.read(secret),
            connect.write("candidate.json", "[5,5,3]"),
            encode(dict(summary="Moved.", change="to the median")),
        ]
        return steps[len(turn.results)]


@unittest.skipUnless(CURRENT, "needs a current Cursor CLI and the macOS sandbox")
class RealCursor(Local):
    def test_a_round_past_its_steps_is_cut_off(self):
        def respond(turn):
            if not turn.results:
                return connect.write("candidate.json", "[5,5,3]")
            return connect.shell("echo again")

        with connect.serve(respond) as server:
            cfg = Config.profile("solo", rounds=1, model=MODEL)
            report = Run(self.root / "run", cfg, demo(), self.ready(server)).execute()
        self.assertEqual((report["stop"], report["winner"]["artifact"]), ("rounds", "[5,5,3]"))
        self.assertEqual(report["winner"]["summary"], f"stopped after {STEP_LIMIT} steps")
        self.assertEqual(report, audit(self.root / "run"))

    def test_a_run_through_the_real_cli(self):
        (self.root / "secret.txt").write_text("TOP SECRET\n")
        (self.root / "AGENTS.md").write_text("PARENT RULES\n")
        skill = connect.login(self.root / "home") / ".cursor" / "skills-cursor" / "own" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: own\ndescription: A skill of the CLI.\n---\n")
        with connect.serve(self.respond) as server:
            cfg = offline(k=2, depth=1, rounds=1, schedule="off", model=MODEL, ordered=False)
            report = Run(self.root / "run", cfg, demo(), self.ready(server)).execute()
            self.assertEqual(server.unexpected, [])
        self.assertEqual(report["calls"], dict(root=1, group=0, worker=2, receiver=0))
        self.assertEqual((report["failed_attempts"], report["stop"]), (0, "rounds"))
        self.assertEqual(report["winner"]["artifact"], "[5,5,3]")
        self.assertEqual(report, audit(self.root / "run"))
        store = Store(self.root / "run")
        replies = [store.get(row["args"]["response"]) for op, row in store.read() if op == "reply"]
        for reply in [r for r in replies if r["artifact"] is not None]:
            command, outside, change = reply["events"]
            self.assertIn("[0,0,0]", command["output"])
            self.assertIn("42", command["output"])
            self.assertIn("Operation not permitted", command["output"])
            self.assertEqual((outside["type"], outside["failed"]), ("read", True))
            self.assertEqual((change["type"], change["failed"]), ("file_change", False))
            self.assertNotIn("TOP SECRET", reply["diagnostic"])
            # Three tool uses and the answer: four model calls.
            one = dict(input=100, cached_input_subset=10, output=20, reasoning_subset=0, model_call=True)
            self.assertEqual(reply["turns"], [one] * 4)
        spent = parse((self.root / "run" / "prismtrace" / "budget.json").read_text())
        self.assertEqual([len(row["model_calls"]) for row in spent["records"]], [1, 4, 4])
        for row in spent["records"]:
            self.assertEqual(
                sum(call["input"] + call["output"] for call in row["model_calls"]), row["charged"]
            )
        # Each worker reached outside twice: with a command and with a file tool.
        self.assertEqual(len(report["access_audit"]), 4)
        for turn in server.requests:
            self.assertNotIn(b"PARENT RULES", turn.context)
            self.assertNotIn(b"SKILL.md", turn.context)
            agent = "Work only inside this directory" in turn.prompt
            self.assertEqual("`candidate.json`:\n\n```\n[0,0,0]\n```" in turn.prompt, agent)
            self.assertEqual((turn.model, turn.parameters), (MODEL, dict(effort="high")))

    def test_refusals_keep_their_class_and_cost_nothing(self):
        answers = {
            "limit": connect.refusal(
                "resource_exhausted", 10, "Usage limit", "You have hit your usage limit"
            ),
            "auth": connect.refusal("unauthenticated"),
            "request": connect.refusal("failed_precondition", CUSTOM, "Blocked", "by the service"),
        }
        with connect.serve(lambda turn: answers[fault]) as server:
            provider = self.ready(server)
            for fault in answers:
                with self.subTest(fault):
                    seen = len(server.requests)
                    request = Request("root", "", 0, "request")
                    reply = provider.call(request, threading.Event(), self.root / fault)
                    self.assertEqual((reply.fault, reply.refused, reply.turns), (fault, True, []))
                    self.assertEqual(len(server.requests), seen + 1)

    def test_an_interrupted_call_stops_its_commands_and_resumes_in_its_workspace(self):
        def respond(turn):
            if resumed:
                return [connect.read("candidate.json"), encode(dict(summary="s", change="c"))][
                    len(turn.results)
                ]
            steps = [
                connect.shell("true"),
                connect.shell("echo '[1,1,1]' > candidate.json; sleep 60; touch late"),
            ]
            return steps[len(turn.results)]

        resumed = False
        with connect.serve(respond) as server:
            provider, cancel, replies = self.ready(server), threading.Event(), []
            files = {"candidate.json": "[0,0,0]"}
            request = Request("worker", "1", 1, "request", files, "candidate.json", agent=True)
            root = self.root / "call"
            call = threading.Thread(target=lambda: replies.append(provider.call(request, cancel, root)))
            call.start()
            file, deadline = root / "work" / "candidate.json", time.monotonic() + 20
            while not file.exists() or "1,1,1" not in file.read_text():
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
            # The first model call was reported. The second is charged at least the same prompt.
            self.assertEqual([turn["input"] for turn in reply.turns], [100, 100])
            self.assertEqual([turn.get("output") for turn in reply.turns], [20, None])
            self.assertFalse(Path(reply.workspace).exists())
            table = subprocess.run(["/bin/ps", "-axo", "command="], capture_output=True, text=True).stdout
            self.assertNotIn(reply.workspace, table)
            resumed = True
            reply = provider.call(request, threading.Event(), root)
            self.assertEqual((reply.error, reply.artifact), ("", "[1,1,1]\n"))
            # The new prompt shows the edited file, not the one the call began with.
            self.assertIn("```\n[1,1,1]\n", server.requests[-1].prompt)
            self.assertNotIn("[0,0,0]", server.requests[-1].prompt)
            self.assertIn("[1,1,1]", server.requests[-1].results[0])

    def test_a_service_failure_is_transient(self):
        # The CLI itself tries a few more times before it gives up.
        with connect.serve(lambda turn: connect.refusal("unavailable")) as server:
            provider = self.provider(server)
            provider.binary, provider.ready = Path(BINARY).resolve(), True
            reply = provider.call(Request("root", "", 0, "request"), threading.Event(), self.root / "call")
            self.assertGreater(len(server.requests), 1)
        self.assertEqual((reply.fault, reply.refused, reply.turns), ("transient", True, []))


@unittest.skipUnless(CURRENT, "needs a current Cursor CLI and the macOS sandbox")
class Protections(Local):
    """The preflight refuses each missing protection."""

    def refused(self, problem, switches=(connect.READ_LIMIT,), **fields):
        with connect.serve(self.respond, switches=switches) as server:
            with self.assertRaisesRegex(ValueError, problem):
                self.provider(server, **fields).preflight()

    def weakened(self, problem, sandbox=None, policy=None, deny=None):
        """Change the same protection in both of the CLI's settings files. Each alone still holds."""
        config, file = Cursor.config, Cursor.policy

        def weak_config(provider, *args):
            made = config(provider, *args)
            made["sandbox"].update(sandbox or {})
            if deny is not None:
                made["permissions"]["deny"] = list(deny)
            return made

        def weak_policy(provider, extra):
            return file(provider, extra) | (policy or {})

        with patch.object(Cursor, "config", weak_config), patch.object(Cursor, "policy", weak_policy):
            self.refused(problem)

    def test_reading_outside(self):
        system = dict(readBoundary="system")
        self.weakened("outside the workspace|leave the workspace", system, system)

    def test_permissions(self):
        self.weakened("leave the workspace", deny=[*cursor.OFF, *cursor.TOOLS[:1]])
        self.weakened("can run commands", deny=[*cursor.OFF, *cursor.SHARED])

    def test_commands(self):
        network = dict(networkPolicy=dict(default="allow"))
        self.weakened("network connections", dict(networkAccess="enabled"), network)
        self.weakened("write inside", policy=dict(type="workspace_readonly"))

    def test_skills(self):
        with patch.object(cursor, "drop_skills", lambda home: None):
            self.refused("adds skills to the prompt")

    def test_account_and_toolchain(self):
        self.refused("read limit for this account", switches=())
        self.refused("toolchain", check=["/usr/bin/false"])


if __name__ == "__main__":
    unittest.main()
