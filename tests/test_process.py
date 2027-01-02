import base64
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from prismcore.cli import backend
from prismcore.config import Config
from prismcore.evaluation.external import External
from prismcore.evaluation.task import demo, load
from prismcore.providers.base import Request
from prismcore.providers.codex import (
    AGENT_DISABLED,
    DISABLED,
    Codex,
    agent_catalog,
    check_agent_tools,
    check_features,
    check_login,
    check_tools,
    loopback,
    parse_events,
    restricted_catalog,
    sandbox,
    track_profile,
)
from prismcore.providers.scripted import Scripted
from prismcore.runtime.accounting import Budget
from prismcore.runtime.engine import Run, audit
from prismcore.workers.protocol import schema
from prismcore.workers.worker import STEP_LIMIT
from prismtrace.storage import Store
from tests import EXAMPLES, responses
from tests.support import PER_INSTANCE, PREFIX, PYTHON, external, nested_sandbox, offline, stub, workspaces

STUB = r"""
cfg = pathlib.Path(sys.argv[sys.argv.index('--output-schema') + 1])
assert json.loads(cfg.read_text())['required'] == ['directions']
assert not pathlib.Path('AGENTS.md').exists()
assert os.listdir('.') == []
assert os.path.dirname(os.getcwd()) == os.path.dirname(os.environ['HOME'])
assert os.environ['CODEX_HOME'] == os.environ['HOME'] + '/cli'
assert sys.stdin.read() == 'request'
assert 'agents.enabled=false' in sys.argv and 'web_search="disabled"' in sys.argv
assert '--ephemeral' in sys.argv and '--ignore-user-config' in sys.argv and '--ignore-rules' in sys.argv
assert 'shell_tool' in sys.argv and 'unified_exec' not in sys.argv
assert '--sandbox' in sys.argv and 'read-only' in sys.argv
assert 'default_permissions="track"' not in sys.argv
assert 'project_doc_max_bytes=0' in sys.argv and 'skills.bundled.enabled=false' in sys.argv
assert 'forced_login_method="chatgpt"' in sys.argv
assert 'model_provider="prismcore"' in sys.argv
(service,) = [arg for arg in sys.argv if arg.startswith('model_providers.')]
assert 'https://chatgpt.com/' in service and 'requires_openai_auth=true' in service
assert 'request_max_retries=0' in service and 'stream_max_retries=0' in service
assert not {'OPENAI_API_KEY', 'CODEX_API_KEY', 'CODEX_ACCESS_TOKEN'} & os.environ.keys()
with open(__file__ + '.log', 'a') as out:
    print(os.getcwd(), file=out)
print('{"type":"thread.started","thread_id":"example"}')
print('{"type":"turn.started"}')
print('{"type":"item.completed","item":{"type":"agent_message","text":"{}"}}')
print('{"type":"turn.completed","usage":{"input_tokens":20,"cached_input_tokens":5,"output_tokens":9,"reasoning_output_tokens":3}}')
"""

# What an agent call looks like from the CLI's side: a workspace, a permission profile, its own tools.
AGENT = r"""
args, cwd = sys.argv, pathlib.Path.cwd()
cfg = pathlib.Path(args[args.index('--output-schema') + 1])
assert json.loads(cfg.read_text())['required'] == ['summary', 'change']
assert cwd not in cfg.parents, 'the schema is outside the workspace'
assert pathlib.Path(args[args.index('--cd') + 1]) == cwd
assert '--sandbox' not in args, 'it would replace the permission profile'
assert 'default_permissions="track"' in args
profile = next(a for a in args if a.startswith('permissions.track.filesystem='))
assert profile == ('permissions.track.filesystem={":minimal"="read",":slash_tmp"="none",'
                   '"/opt/tool chain"="read",":workspace_roots"={"."="write"}}'), profile
assert 'permissions.track.network.enabled=false' in args
assert 'project_doc_max_bytes=0' in args and 'skills.bundled.enabled=false' in args
disabled = {args[n + 1] for n, a in enumerate(args) if a == '--disable'}
assert not disabled & {'shell_tool', 'code_mode', 'code_mode_only', 'code_mode_host'}, 'agents keep the shell'
assert {'apps', 'plugins', 'memories', 'multi_agent', 'multi_agent_v2'} <= disabled
assert 'agents.enabled=false' in args and 'memories.use_memories=false' in args
assert 'web_search="disabled"' in args and 'model_reasoning_effort="high"' in args
home = pathlib.Path(os.environ['CODEX_HOME'])
assert cwd not in home.parents and home != cwd, 'the Codex home is outside the workspace'
assert os.environ['HOME'] == str(cwd) and os.environ['TMPDIR'] == str(cwd / '.tmp')
assert not pathlib.Path('AGENTS.md').exists()
assert sorted(p.name for p in cwd.iterdir()) == ['.tmp', 'candidate.json', 'context']
assert 'Work only inside this directory' in sys.stdin.read()
feedback = json.loads(pathlib.Path('context/feedback.json').read_text())
pathlib.Path('candidate.json').write_text('[6,4,2]')
show(type='thread.started', thread_id='example')
show(type='turn.started')
show(type='item.started', item=dict(id='i1', type='command_execution', command="/bin/zsh -lc 'cat candidate.json'", status='in_progress'))
show(type='item.completed', item=dict(id='i1', type='command_execution', command="/bin/zsh -lc 'cat candidate.json'",
     aggregated_output='[0,0,0]', exit_code=0, status='completed'))
show(type='item.completed', item=dict(id='i2', type='file_change', changes=[dict(path='candidate.json', kind='update')], status='completed'))
show(type='item.completed', item=dict(id='i3', type='tool_call', tool='exec', status='completed'))
show(type='item.completed', item=dict(id='i4', type='hologram', status='completed'))
show(type='session.something_new', detail='never seen before')
show(type='item.started', item=dict(id='i5', type='command_execution', command="/bin/zsh -lc 'sleep 1'", status='in_progress'))
show(type='item.completed', item=dict(id='i6', type='agent_message', text=json.dumps(dict(summary='s', change='c' * 2000))))
show(type='turn.completed')
"""

SCORER = r"""
import json, os, sys
data = json.load(sys.stdin)
assert 'OPENAI_API_KEY' not in os.environ
assert not os.path.exists('AGENTS.md')
assert set(data) == {'artifact', 'name', 'instances', 'limits', 'sandbox', 'work'}
assert data['limits'] is None and data['sandbox'] is None
rows = [dict(status="ok",score=1,feedback="ok") for x in data['instances']]
print(json.dumps(dict(status="ok",score=1,feedback=rows)))
"""

# An untrusted candidate. Each instance names something it tries.
CANDIDATE = r"""
import json, pathlib, socket, sys, time
kind, target = json.load(open("instance.json"))
answer = "done"
try:
    if kind == "sleep":
        time.sleep(30)
    elif kind == "spin":
        while True:
            pass
    elif kind == "memory":
        block = bytearray(b"x") * (600 << 20)
    elif kind == "crash":
        sys.exit(3)
    elif kind == "network":
        socket.create_connection(("127.0.0.1", target), timeout=1).close()
        answer = "connected"
    elif kind == "read":
        answer = "read " + pathlib.Path(target).read_text()
    elif kind == "write":
        pathlib.Path(target).write_text("written")
        answer = "written"
    elif kind == "driver":
        found = [str(p) for p in pathlib.Path.cwd().parent.parent.rglob("*") if p.name == "driver.py"]
        answer = "read " + pathlib.Path(found[0]).read_text()[:20]
except (OSError, IndexError) as problem:
    answer = "blocked"
json.dump(answer, open("answer.json", "w"))
"""


def process_table():
    try:
        return subprocess.run(["/bin/ps", "-axo", "pid="], capture_output=True).returncode == 0
    except OSError:
        return False


def instance(kind, expected="done", target=None):
    return dict(input=[kind, target], expected=expected)


class Adapter(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.file = self.root / "stub.py"
        # The outer sandbox lets only the native binary execute, and a stub is a script.
        outer = patch("prismcore.providers.codex.sandbox", lambda binary, *_, **__: [str(binary)])
        outer.start()
        self.addCleanup(outer.stop)
        self.request = Request("root", "root", 0, "request")
        files = {"candidate.json": "[0,0,0]", "context/feedback.json": "{}"}
        self.work = Request(
            "worker",
            "solo",
            1,
            "Improve it.\nWork only inside this directory.",
            files,
            "candidate.json",
            True,
        )
        self.cancel = threading.Event()

    def provider(self, code, **settings):
        return stub(self.root, code, **settings)

    def test_process_boundary_and_cleanup(self):
        provider = self.provider(STUB)
        with patch.dict(
            os.environ, OPENAI_API_KEY="dummy", CODEX_API_KEY="dummy", CODEX_ACCESS_TOKEN="dummy"
        ):
            for _ in range(2):
                response = provider.call(self.request, self.cancel)
                self.assertEqual(response.body, {}, response.diagnostic)
                self.assertEqual(response.error, "")
                self.assertEqual(response.turns[0]["cached_input_subset"], 5)
                self.assertIsNone(response.artifact)
        paths = Path(str(self.file) + ".log").read_text().splitlines()
        self.assertEqual(len(set(paths)), 2)
        self.assertFalse(any(Path(p).exists() for p in paths))

    def test_agent_call_works_in_a_private_workspace(self):
        provider = self.provider(AGENT, toolchain=["/opt/tool chain"])
        response = provider.call(self.work, self.cancel)
        # Tools, an unknown item, an unknown event and no usage at all: none of them is an error.
        self.assertEqual(response.error, "", response.diagnostic)
        self.assertEqual(response.artifact, "[6,4,2]")
        self.assertEqual((response.body["summary"], len(response.body["change"])), ("s", 2000))
        kinds = [event["type"] for event in response.events]
        self.assertEqual(
            kinds,
            ["command_execution", "file_change", "tool_call", "hologram", "unknown", "command_execution"],
        )
        first, last = response.events[0], response.events[-1]
        self.assertEqual(
            (first["command"], first["output"], first["exit_code"]),
            ("/bin/zsh -lc 'cat candidate.json'", "[0,0,0]", 0),
        )
        self.assertEqual(last["status"], "in_progress")
        self.assertEqual(response.events[4], dict(type="unknown", event="session.something_new"))
        # The turn never reported usage. The estimator charges it and the reply stands.
        self.assertEqual(response.turns, [{}])
        self.assertEqual(Budget(offline()).charge("worker", response.turns, 1)["estimated"], 256)
        self.assertFalse(Path(response.workspace).exists())
        self.assertFalse(hasattr(response, "violation"))

    def test_failed_or_interrupted_agent_still_exports_its_file(self):
        failed = self.provider(AGENT + "\nsys.exit(7)", toolchain=["/opt/tool chain"]).call(
            self.work, self.cancel
        )
        self.assertEqual((failed.error, failed.artifact), ("process failed", "[6,4,2]"))
        slow = self.provider(AGENT + "\nimport time\ntime.sleep(30)", toolchain=["/opt/tool chain"])
        threading.Timer(1, self.cancel.set).start()
        stopped = slow.call(self.work, self.cancel)
        self.assertEqual((stopped.error, stopped.artifact), ("interrupted", "[6,4,2]"))
        self.assertLess(stopped.duration, 20)
        self.assertEqual(stopped.turns, [{}])
        self.assertTrue(slow.call(self.work, self.cancel).refused)
        gone = self.provider("import os\nos.remove('candidate.json')", toolchain=[]).call(
            self.work, threading.Event()
        )
        self.assertIsNone(gone.artifact)
        self.assertEqual(gone.artifact_error, "candidate.json was missing when the call ended")

    def test_malformed_no_retry(self):
        provider = self.provider(STUB + "\nprint('bad json')")
        response = provider.call(self.request, self.cancel)
        self.assertEqual(response.error, "malformed process output")
        self.assertEqual(len(response.turns), 1)
        self.assertEqual(len(Path(str(self.file) + ".log").read_text().splitlines()), 1)

    def test_tool_events_and_missing_usage_are_not_errors(self):
        head = '{"type":"thread.started"}\n{"type":"turn.started"}\n'
        tail = (
            '\n{"type":"item.completed","item":{"type":"agent_message","text":"{\\"summary\\":\\"s\\"}"}}\n'
        )
        command = '{"type":"item.started","item":{"id":"a","type":"command_execution","command":"ls"}}'
        for usage in (
            "{}",
            '{"input_tokens":20}',
            '{"input_tokens":20,"cached_input_tokens":21,"output_tokens":9}',
        ):
            result = parse_events(head + command + tail + '{"type":"turn.completed","usage":' + usage + "}")
            self.assertEqual(result.error, "")
            self.assertEqual(result.body, {"summary": "s"})
            self.assertEqual(len(result.turns), 1)
            self.assertEqual(result.events, [dict(type="command_execution", command="ls")])
        self.assertEqual(result.turns[0], dict(input=20, cached_input_subset=21, output=9))
        # Impossible subsets are not trusted by the ledger, and the reply is kept.
        self.assertEqual(Budget(offline(max_response=10)).charge("worker", result.turns, 1)["estimated"], 40)
        self.assertEqual(parse_events(head + tail + '{"type":"turn.completed"}').turns, [{}])
        # The CLI prints zero counts when its provider sent none. That is missing usage too.
        zero = dict(input=0, cached_input_subset=0, output=0, reasoning_subset=0)
        self.assertEqual(Budget(offline()).charge("worker", [zero], 1)["estimated"], 256)
        self.assertTrue(parse_events('{"type":"thread.started"}').error)
        # A final message that is not JSON leaves the body empty. The state decides what that means.
        plain = parse_events(head + '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}')
        self.assertIsNone(plain.body)

    def test_transport_warning_is_not_tool_execution(self):
        events = (
            '{"type":"thread.started"}\n{"type":"turn.started"}\n'
            '{"type":"item.completed","item":{"type":"error","severity":"warning","message":"transport"}}\n'
            '{"type":"turn.failed","error":{"message":"routing failed"}}'
        )
        result = parse_events(events)
        self.assertEqual((result.error, result.fault), ("turn failed: routing failed", "transient"))
        self.assertEqual(result.events, [])

    def test_partial_second_turn_preserves_charges(self):
        events = (
            '{"type":"thread.started"}\n{"type":"turn.started"}\n'
            '{"type":"turn.completed","usage":{"input_tokens":15,"output_tokens":3,'
            '"cached_input_tokens":0,"reasoning_output_tokens":1}}\n{"type":"turn.started"}'
        )
        result = parse_events(events)
        self.assertTrue(result.error)
        self.assertEqual(len(result.turns), 2)
        self.assertEqual(result.turns[0]["input"], 15)
        self.assertEqual(result.turns[1], {})

    def test_cancel(self):
        provider = self.provider("import time\ntime.sleep(30)")
        threading.Timer(0.3, self.cancel.set).start()
        self.assertEqual(provider.call(self.request, self.cancel).error, "interrupted")
        self.assertTrue(provider.call(self.request, self.cancel).refused)

    def test_long_prompt_reaches_a_slow_reader(self):
        # Far more than a pipe holds, read long after the first poll of the call.
        prompt = "0123456789abcdef" * 65536
        request = replace(self.request, prompt=prompt)
        code = (
            "import hashlib, time\n"
            "time.sleep(1)\n"
            "data = sys.stdin.buffer.read()\n"
            "body = json.dumps(dict(size=len(data), digest=hashlib.sha256(data).hexdigest()))\n"
            "show(type='thread.started')\n"
            "show(type='turn.started')\n"
            "show(type='item.completed', item=dict(type='agent_message', text=body))\n"
            "show(type='turn.completed')\n"
        )
        # Without this, a prompt that never arrives in full would hang the test.
        guard = threading.Timer(20, self.cancel.set)
        guard.start()
        self.addCleanup(guard.cancel)
        response = self.provider(code).call(request, self.cancel)
        self.assertEqual(response.error, "", response.diagnostic)
        digest = hashlib.sha256(prompt.encode()).hexdigest()
        self.assertEqual(response.body, dict(size=1 << 20, digest=digest))
        # Cancelling still stops a call whose prompt was never read.
        cancel = threading.Event()
        threading.Timer(0.5, cancel.set).start()
        stopped = self.provider("import time\ntime.sleep(30)").call(request, cancel)
        self.assertEqual(stopped.error, "interrupted")
        self.assertLess(stopped.duration, 20)

    @unittest.skipUnless(process_table(), "this process cannot read the process table (it may be sandboxed)")
    def test_cancel_stops_commands_in_their_own_process_groups(self):
        # As the CLI does for an agent's commands: a child in a session of its own, still running.
        marker = self.root / "child.pid"
        code = (
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'], start_new_session=True)\n"
            f"open({str(marker)!r}, 'w').write(str(child.pid))\n"
            "time.sleep(600)\n"
        )
        provider = self.provider(code)
        threading.Timer(1, self.cancel.set).start()
        self.assertEqual(provider.call(self.request, self.cancel).error, "interrupted")
        child = int(marker.read_text())
        for _ in range(50):
            if subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(child)], capture_output=True).returncode:
                break
            time.sleep(0.1)
        else:
            os.kill(child, 9)
            self.fail("a command outlived its cancelled call")

    def test_fail_closed_preflight(self):
        with self.assertRaises(ValueError):
            Codex("model", "high", command=["/usr/bin/false"]).preflight()
        self.assertTrue(schema("worker")["additionalProperties"] is False)
        for endpoint in ("https://api.openai.com/v1", "http://example.com:80/v1", "http://127.0.0.1/v1"):
            with self.assertRaises(ValueError):
                loopback(endpoint)
        self.assertEqual(loopback("http://127.0.0.1:4010/v1"), 4010)
        # A stand-in endpoint reaches no model, so it can never be used for a live run.
        self.assertTrue(Codex("model", "high", endpoint="http://127.0.0.1:4010/v1").simulated)
        self.assertFalse(Codex("model", "high").simulated)

    def test_chatgpt_only(self):
        cfg = Config.profile(
            "solo",
            live=True,
            model="example",
            tokens=100,
            reserve=9,
            max_response=9,
            backoff=1,
            outage=2,
            call_failures=3,
        )
        with patch.dict(os.environ, {}, clear=True):
            provider = backend(cfg, demo())
            self.assertIsInstance(provider, Codex)
            self.assertEqual((provider.toolchain, provider.check), ([], None))
        check_login("Logged in using ChatGPT\n")
        for status in ("Logged in using an API key", "Not logged in", "Logged in using ChatGPT\nAPI key"):
            with self.assertRaises(ValueError):
                check_login(status)

    def test_unified_exec_is_independent_of_the_shell_gate(self):
        states = "\n".join(f"{name} stable false" for name in DISABLED) + "\nunified_exec stable true"
        check_features(states)
        for flag in ("shell_tool", "apps", "multi_agent_v2"):
            with self.assertRaises(ValueError):
                check_features(states.replace(f"{flag} stable false", f"{flag} stable true"))

    def test_agent_features(self):
        self.assertFalse(
            {"shell_tool", "code_mode", "code_mode_only", "code_mode_host"} & set(AGENT_DISABLED)
        )
        self.assertLessEqual(
            {"apps", "plugins", "memories", "multi_agent", "multi_agent_v2"}, set(AGENT_DISABLED)
        )
        states = "\n".join(f"{name} stable false" for name in AGENT_DISABLED) + "\nshell_tool stable true"
        check_features(states, AGENT_DISABLED)
        with self.assertRaises(ValueError):
            check_features(states.replace("plugins stable false", "plugins stable true"), AGENT_DISABLED)

        def offered(*namespaces, nested=("exec_command", "apply_patch")):
            text = "".join(
                f"### `{name}`\ndeclare const tools: {{ {name}(): unknown }};\n" for name in nested
            )
            tools = [
                dict(type="namespace", name=name, tools=[dict(name=t, description=text) for t in names])
                for name, names in namespaces
            ]
            return {"input": [{"type": "message"}, {"type": "additional_tools", "tools": tools}]}

        check_agent_tools(offered(("functions", ["exec", "wait"])))
        for exposure in (
            offered(("functions", ["wait"])),
            offered(("functions", ["exec", "spawn_agent"])),
            offered(("functions", ["exec"]), ("web", ["search"])),
            offered(("functions", ["exec"]), nested=["apply_patch"]),
            offered(("functions", ["exec"]), nested=["exec_command", "web__search"]),
            offered(("functions", ["exec"]), nested=["exec_command", "spawn_agent"]),
            offered(("functions", ["exec"]), nested=["exec_command", "mcp__files__read"]),
            {"tools": [{"name": "web_search"}], "input": []},
            {"input": [{"type": "additional_tools", "tools": [{"type": "function", "name": "exec"}]}]},
        ):
            with self.assertRaises(ValueError):
                check_agent_tools(exposure)

    def test_track_profile(self):
        self.assertEqual(
            track_profile(["/opt/py 3"]),
            [
                "-c",
                'permissions.track.filesystem={":minimal"="read",":slash_tmp"="none","/opt/py 3"="read",'
                '":workspace_roots"={"."="write"}}',
                "-c",
                "permissions.track.network.enabled=false",
            ],
        )
        line = Codex("m", "high", toolchain=["/opt/py"]).command_line("/s.json", work="/w")
        self.assertNotIn("--sandbox", line)
        self.assertIn('default_permissions="track"', line)
        self.assertEqual(line[line.index("--cd") + 1], "/w")
        plain = Codex("m", "high").command_line("/s.json")
        self.assertEqual(plain[plain.index("--sandbox") + 1], "read-only")
        self.assertFalse(any("permissions.track" in arg for arg in plain))

    def test_reject_tools_on_both_surfaces(self):
        check_tools({"tools": [], "input": []})
        for name in ("exec", "exec_command", "web_search", "apply_patch", "mcp", "spawn_agent"):
            tool = {"name": name, "type": "function"}
            with self.assertRaises(ValueError):
                check_tools({"tools": [tool], "input": []})
            with self.assertRaises(ValueError):
                check_tools({"input": [{"type": "additional_tools", "tools": [tool]}]})
        with self.assertRaises(ValueError):
            check_tools(
                {
                    "input": [
                        {
                            "type": "additional_tools",
                            "tools": [
                                {"type": "namespace", "name": "functions", "tools": [{"name": "exec"}]}
                            ],
                        }
                    ]
                }
            )

    def test_model_catalogs(self):
        original = {
            "slug": "example",
            "tool_mode": "code_mode_only",
            "shell_type": "unified_exec",
            "apply_patch_tool_type": "freeform",
            "experimental_supported_tools": ["clock"],
            "include_plugin_usage_instructions": True,
        }
        source = self.root / "models_cache.json"
        source.write_text(json.dumps({"models": [original]}))
        restricted = json.loads(restricted_catalog(self.root, "example"))["models"][0]
        self.assertEqual(restricted["tool_mode"], "direct")
        self.assertEqual(restricted["shell_type"], "disabled")
        self.assertIsNone(restricted["apply_patch_tool_type"])
        self.assertEqual(restricted["experimental_supported_tools"], [])
        # An agent keeps the model's own shell and code mode. Only the plugin, skill and app notes go.
        agent = json.loads(agent_catalog(self.root, "example"))["models"][0]
        self.assertEqual(
            {k: agent[k] for k in original if not k.startswith("include")},
            {k: v for k, v in original.items() if not k.startswith("include")},
        )
        self.assertFalse(
            agent["include_plugin_usage_instructions"] or agent["include_skills_usage_instructions"]
        )
        self.assertEqual(json.loads(source.read_text())["models"][0], original)
        with self.assertRaises(ValueError):
            restricted_catalog(self.root, "unknown")

    def test_private_login_and_workspace(self):
        provider = self.provider("")
        for role, agent in (("root", False), ("worker", True)):
            root = self.root / f"session-{agent}"
            root.mkdir()
            with provider.session(root, role, agent) as (cmd, env, work):
                home = Path(env["CODEX_HOME"])
                # The login is linked into the CLI's private home, never into the workspace.
                self.assertEqual([p.name for p in work.iterdir()], [".tmp"] if agent else [])
                self.assertFalse(home == work or work in home.parents)
                self.assertEqual((home / "auth.json").readlink(), provider.auth)
                self.assertEqual(cmd[0], str(provider.binary))
                private = {"HOME", "CODEX_HOME", "TMPDIR", "PATH"}
                if agent:
                    self.assertEqual(set(env), private | {"TMPPREFIX"})
                    self.assertEqual(env["HOME"], str(work))
                else:
                    self.assertEqual(set(env), private | {"SSL_CERT_FILE"})
                    self.assertEqual(env["SSL_CERT_FILE"], "/private/etc/ssl/cert.pem")
            # Only the workspace outlives a try. The saved login itself is untouched.
            self.assertEqual([p.name for p in root.iterdir()], ["work"])
            self.assertEqual(provider.auth.read_text(), "fake login")

    def test_agent_heredocs_use_the_workspace(self):
        # zsh ignores TMPDIR for heredocs and puts their temporary files at TMPPREFIX.
        with self.provider("").session(self.root / "session", "worker", True) as (_, env, work):
            prefix = Path(env["TMPPREFIX"])
            self.assertIn(work, prefix.parents)
            self.assertTrue(prefix.parent.is_dir())

    @unittest.skipUnless(sys.platform == "darwin", "sandbox-exec is part of macOS")
    def test_only_direction_calls_use_the_outer_sandbox(self):
        provider = self.provider("", endpoint="http://127.0.0.1:9/v1")
        with patch("prismcore.providers.codex.sandbox", sandbox):
            for role, agent in (("root", False), ("worker", True)):
                with provider.session(self.root / role, role, agent) as (cmd, _, _):
                    # Codex sandboxes each command of an agent with the profile instead.
                    self.assertEqual(cmd[0], str(provider.binary) if agent else "/usr/bin/sandbox-exec")


class Evaluators(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_driver_and_digest(self):
        task, scorer = external(self.root, SCORER, demo().training)
        result = scorer.score("data", task.training)
        self.assertEqual(result.status, "ok", result.diagnostic)
        (self.root / "driver.py").write_text(SCORER + "\n# modified")
        self.assertEqual(scorer.score("data", task.training).status, "tampered")
        with self.assertRaisesRegex(ValueError, "recorded digests"):
            External(task, {"driver.py": self.root / "driver.py"})

    def test_driver_failures(self):
        for code, outcome in [
            ("print('invalid')", "invalid_output"),
            ("raise RuntimeError", "infrastructure"),
        ]:
            task, scorer = external(self.root / outcome, code, demo().training)
            result = scorer.score("data", task.training)
            self.assertEqual((result.status, result.score), (outcome, None))
        bad = 'import json\nprint(json.dumps(dict(status="ok", score=float("nan"), feedback=[])))'
        task, scorer = external(self.root / "nan", bad, [1])
        self.assertEqual(scorer.score("data", task.training).status, "invalid_output")

    def test_limits_come_from_the_task(self):
        import prismcore.evaluation.external as module

        source = Path(module.__file__).read_text()
        for word in ("RLIMIT", "timeout=", "65536"):
            self.assertNotIn(word, source)
        limits = dict(time=7, cpu=3, memory=123456789)
        task, scorer = external(self.root, SCORER, [1], limits=limits)
        line = scorer.launcher
        self.assertEqual([line[line.index(f"--{name}") + 1] for name in limits], ["7", "3", "123456789"])
        self.assertEqual(line[line.index("--read") + 1], PREFIX)
        self.assertNotEqual(
            scorer.identity, external(self.root / "b", SCORER, [1], limits=dict(limits, time=8))[1].identity
        )

    def test_task_file(self):
        task, sources = load(EXAMPLES / "task.json")
        self.assertEqual(
            (task.artifact, task.artifact_bytes, task.evaluator["entry"]),
            ("candidate.json", 65536, [PYTHON, "squared.py"]),
        )
        self.assertEqual(External(task, sources).score("[4,7]", [[4, 7]]).score, 0)
        with self.assertRaisesRegex(ValueError, "KERNEL_TAKEHOME"):
            load(EXAMPLES / "kernel" / "task.json", {})

    @unittest.skipUnless(nested_sandbox(), "this process cannot start a sandbox (it may be inside one)")
    def test_one_failed_instance_out_of_five_gives_the_mean(self):
        limits = dict(time=1.5, cpu=5, memory=1 << 30)
        training = [instance("ok"), instance("ok"), instance("sleep"), instance("ok"), instance("ok")]
        task, scorer = external(
            self.root, PER_INSTANCE, training, limits=limits, artifact="main.py", initial=CANDIDATE
        )
        result = scorer.score(CANDIDATE, training)
        self.assertEqual([row["status"] for row in result.feedback], ["ok", "ok", "timeout", "ok", "ok"])
        self.assertEqual([row["score"] for row in result.feedback], [1, 1, 0, 1, 1])
        self.assertEqual((result.status, result.score), ("ok", 0.8))
        # The same result through a run: the candidate is eligible and wins with the mean.
        report = Run(
            self.root / "run", Config.profile("solo", rounds=1), task, Scripted(), scorer=scorer
        ).execute()
        self.assertEqual((report["winner"]["score"], report["winner"]["status"]), (0.8, "ok"))
        self.assertEqual(report, audit(self.root / "run"))

    @unittest.skipUnless(nested_sandbox(), "this process cannot start a sandbox (it may be inside one)")
    def test_candidate_child_is_confined(self):
        outside = self.root / "held-out.txt"
        outside.write_text("HELD OUT")
        created = self.root / "created.txt"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(0)
            training = [
                instance("network", "blocked", listener.getsockname()[1]),
                instance("read", "blocked", str(outside)),
                instance("write", "blocked", str(created)),
                instance("driver", "blocked"),
                instance("read", "blocked", str(Path.home())),
            ]
            limits = dict(time=20, cpu=20, memory=1 << 30)
            task, scorer = external(
                self.root / "task", PER_INSTANCE, training, limits=limits, artifact="main.py"
            )
            result = scorer.score(CANDIDATE, training)
            self.assertEqual([row["status"] for row in result.feedback], ["ok"] * 5, result)
            self.assertEqual(result.score, 1)
            with self.assertRaises(BlockingIOError):
                listener.accept()
        self.assertFalse(created.exists())

    @unittest.skipUnless(nested_sandbox(), "this process cannot start a sandbox (it may be inside one)")
    def test_candidate_child_limits(self):
        limits = dict(time=3, cpu=1, memory=200 << 20)
        training = [instance("spin"), instance("memory"), instance("crash"), instance("sleep")]
        task, scorer = external(self.root, PER_INSTANCE, training, limits=limits, artifact="main.py")
        result = scorer.score(CANDIDATE, training)
        self.assertEqual(
            [row["status"] for row in result.feedback], ["timeout", "memory", "crash", "timeout"]
        )
        self.assertEqual(result.score, 0)
        # The launcher says how memory was limited on this system.
        self.assertIn(result.feedback[1]["feedback"], ("enforced by the kernel", "checked after exit"))


KERNEL = os.environ.get("KERNEL_TAKEHOME")


@unittest.skipUnless(
    KERNEL and Path(KERNEL, "perf_takehome.py").is_file(), "set KERNEL_TAKEHOME to a local checkout"
)
@unittest.skipUnless(nested_sandbox(), "this process cannot start a sandbox (it may be inside one)")
class Kernel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.task, cls.sources = load(EXAMPLES / "kernel" / "task.json")
        cls.scorer = External(cls.task, cls.sources)

    def test_nothing_is_vendored(self):
        self.assertEqual(
            sorted(p.name for p in (EXAMPLES / "kernel").iterdir() if p.name != "__pycache__"),
            ["README.md", "build.py", "driver.py", "score.py", "task.json"],
        )
        self.assertEqual(self.task.initial, Path(KERNEL, "perf_takehome.py").read_text())
        self.assertEqual(self.task.artifact, "perf_takehome.py")
        self.assertIsNone(self.task.artifact_bytes)

    def test_starting_code_scores_the_baseline(self):
        result = self.scorer.score(self.task.initial, self.task.training)
        self.assertEqual((result.status, result.score), ("ok", 147734), result)
        self.assertEqual(result.feedback[0]["feedback"]["checks_passed"], 8)

    def test_broken_kernels_score_the_penalty(self):
        wrong = self.task.initial.replace(
            '("store", ("store", tmp_addr, tmp_val))', '("store", ("store", tmp_addr, tmp_idx))'
        )
        self.assertNotEqual(wrong, self.task.initial)
        loop = self.task.initial.replace(
            'self.instrs.append({"flow": [("pause",)]})', 'self.instrs.append({"flow": [("jump", 0)]})'
        )
        cheat = (
            self.task.initial
            + "\nimport problem\nproblem.N_CORES = 8\nproblem.Machine.run = lambda self: None\n"
        )
        for artifact, status in [
            (wrong, "wrong_answer"),
            ("def broken(:\n", "crash"),
            (self.task.initial.replace("class KernelBuilder", "class Renamed"), "crash"),
        ]:
            result = self.scorer.score(artifact, self.task.training)
            self.assertEqual((result.status, result.score), (status, 295468), result)
        # A kernel that never halts ends at the task's time limit. A shorter one keeps this test quick.
        spec = dict(self.task.evaluator, limits=dict(self.task.evaluator["limits"], time=10))
        result = External(replace(self.task, evaluator=spec), self.sources).score(loop, self.task.training)
        self.assertEqual((result.status, result.score), ("timeout", 295468), result)
        # Changing the simulator module inside the child changes nothing: the driver runs the pristine one.
        self.assertEqual(self.scorer.score(cheat, self.task.training).score, 147734)

    def test_run_scores_the_kernel(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config.profile("solo", rounds=1)
            report = Run(Path(tmp) / "run", cfg, self.task, Scripted(), scorer=self.scorer).execute()
            self.assertEqual(report["winner"]["score"], 147734)
            self.assertEqual(report["final_score"], 147734)
            first = workspaces(Store(Path(tmp) / "run"))[0]
            self.assertEqual(
                set(first["files"]),
                {"perf_takehome.py", "problem.py", "tests/frozen_problem.py", "tests/submission_tests.py"}
                | {
                    "context/feedback.json",
                    "context/attempts.jsonl",
                    "context/tune.py",
                    "context/tune.json",
                    "score.py",
                },
            )
            self.assertNotIn("driver.py", "".join(first["files"]))
            self.assertEqual(report, audit(Path(tmp) / "run"))


class Infrastructure(unittest.TestCase):
    def test_prepare_keeps_a_partial_edit(self):
        from prismcore.providers.base import Request, prepare

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        (work / ".tmp").mkdir()
        request = Request("worker", "solo", 1, "p", {"candidate.json": "[0,0,0]"}, "candidate.json", True)
        prepare(request, work)
        (work / "candidate.json").write_text("[1,0,0]")
        prepare(request, work)
        self.assertEqual((work / "candidate.json").read_text(), "[1,0,0]")


def installed_codex():
    import shutil

    found = shutil.which("codex")
    cache = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "models_cache.json"
    if not found or not cache.is_file():
        return None
    models = json.loads(cache.read_text())["models"]
    return next((m["slug"] for m in models if m.get("tool_mode") == "code_mode_only"), None)


MODEL = installed_codex()


@unittest.skipUnless(MODEL, "the Codex CLI and its saved model catalog are not installed")
@unittest.skipUnless(nested_sandbox(), "this process cannot start a sandbox (it may be inside one)")
class RealCli(unittest.TestCase):
    """The real Codex CLI, driven by a local stand-in Responses server. No model, no login, no network."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.secret = self.root / "outside" / "secret.txt"
        self.secret.parent.mkdir()
        self.secret.write_text("TOP SECRET\n")

    def respond(self, payload):
        if responses.role(payload) == "directions":
            rows = [
                dict(representation=f"array {n}", construction="build", improvement="search") for n in (1, 2)
            ]
            return [responses.message({"directions": rows})]
        step = responses.step(payload)
        if step == 0:
            command = f"cat candidate.json; cat {self.secret}; {PYTHON} -c 'print(6*7)'; echo finished"
            return [responses.shell(1, command)]
        if step == 1:
            edit = "*** Begin Patch\n*** Update File: candidate.json\n@@\n-[0,0,0]\n+[5,5,3]\n*** End Patch\n"
            return [responses.patch(2, edit)]
        return [
            responses.message(
                {"summary": "Moved to the median.", "change": "line one\nline two " + "x" * 2000}
            )
        ]

    def provider(self, server):
        provider = Codex(
            MODEL, "high", toolchain=[PREFIX], check=[PYTHON, "-c", "print(1)"], endpoint=server.endpoint
        )
        self.assertRegex(provider.preflight(), r"^codex-cli \d")
        return provider

    def test_worker_round_through_the_real_cli(self):
        with responses.serve(self.respond) as server:
            cfg = offline(k=2, depth=1, rounds=1, schedule="off", model=MODEL, ordered=False)
            report = Run(self.root / "run", cfg, demo(), self.provider(server)).execute()
            self.assertEqual(server.authorized, 0)
        self.assertEqual(report["calls"], dict(root=1, group=0, worker=2, receiver=0))
        self.assertEqual(report["failed_attempts"], 0)
        # The edited artifact was read back and scored by the evaluator.
        # [5,5,3] is 3, 3 and 0 away from the three training targets.
        self.assertEqual({row["score"] for row in report["trace"]}, {2.0})
        self.assertEqual(report["winner"]["artifact"], "[5,5,3]\n")
        self.assertEqual(report["winner"]["change"], "line one line two " + "x" * 2000)
        self.assertEqual(report["tool_events"]["command_execution"], 2)
        self.assertEqual(report["tool_events"]["file_change"], 2)
        store = Store(self.root / "run")
        replies = [store.get(row["args"]["response"]) for op, row in store.read() if op == "reply"]
        workers = [r for r in replies if r["artifact"] is not None]
        self.assertEqual(len(workers), 2)
        for reply in workers:
            self.assertEqual(reply["error"], "")
            command = next(e for e in reply["events"] if e["type"] == "command_execution")
            # The command ran inside the workspace. The outside file stayed unreadable.
            self.assertIn("[0,0,0]", command["output"])
            self.assertIn("42", command["output"])
            self.assertIn("finished", command["output"])
            self.assertIn("Operation not permitted", command["output"])
            self.assertNotIn("TOP SECRET", reply["diagnostic"])
            self.assertEqual(
                reply["turns"], [dict(input=300, cached_input_subset=30, output=60, reasoning_subset=15)]
            )
        # The audit names the command that reached outside. It changed nothing else.
        self.assertEqual(len(report["access_audit"]), 2)
        for finding in report["access_audit"]:
            self.assertIn(str(self.secret), finding["command"])
            self.assertIn(f"names {self.secret}", finding["evidence"])
        self.assertEqual(report["stop"], "rounds")
        self.assertEqual(report, audit(self.root / "run"))
        # What the model was sent: the workspace instructions, no repository instructions, no extra tools.
        for payload in server.requests:
            text = json.dumps(payload)
            self.assertNotIn("Contributor instructions", text)
            shown = json.dumps("`candidate.json`:\n\n```\n[0,0,0]\n```")[1:-1]
            self.assertEqual(shown in text, responses.role(payload) == "summary")
            # The toolchain brings a working python3. The placeholders of macOS do not run.
            self.assertEqual("do not run here: `cc`" in text, responses.role(payload) == "summary")
            if responses.role(payload) == "summary":
                self.assertIn("Work only inside this directory", text)
                check_agent_tools(payload)
            else:
                check_tools(payload)

    def test_a_round_past_its_steps_is_cut_off(self):
        def respond(payload):
            step = responses.step(payload)
            return self.respond(payload) if step < 2 else [responses.shell(step + 1, "echo again")]

        with responses.serve(respond) as server:
            cfg = Config.profile("solo", rounds=1, model=MODEL)
            report = Run(self.root / "run", cfg, demo(), self.provider(server)).execute()
        self.assertEqual((report["stop"], report["winner"]["artifact"]), ("rounds", "[5,5,3]\n"))
        self.assertEqual(report["winner"]["summary"], f"stopped after {STEP_LIMIT} steps")
        # The stand-in answers at once, so a few more requests fit in before the output is read again.
        self.assertLess(len(server.requests), 2 * STEP_LIMIT)
        self.assertEqual(report, audit(self.root / "run"))

    def test_missing_usage_is_estimated(self):
        with responses.serve(self.respond, silent=True) as server:
            cfg = Config.profile("solo", rounds=1, model=MODEL)
            report = Run(self.root / "run", cfg, demo(), self.provider(server)).execute()
        self.assertEqual((report["trace"][0]["status"], report["trace"][0]["score"]), ("ok", 2.0))
        # The CLI printed zero counts for the turn. The estimator charged the call reserve instead.
        usage = report["usage"]
        self.assertEqual(
            (usage["tokens"], usage["estimated"], usage["simulated"]), (cfg.reserve, cfg.reserve, 0)
        )
        self.assertEqual(report, audit(self.root / "run"))

    def prompt_text(self, payload):
        chunks = []
        for item in payload.get("input", []):
            if item.get("type") == "message":
                content = item.get("content")
                if isinstance(content, str):
                    chunks.append(content)
                elif isinstance(content, list):
                    chunks.extend(part.get("text", "") for part in content if isinstance(part, dict))
        return "\n".join(chunks)

    def respond_demo(self, payload):
        if responses.role(payload) == "directions":
            rows = [
                dict(representation=f"array {n}", construction="build", improvement="search") for n in (1, 2)
            ]
            return [responses.message({"directions": rows})]
        if responses.role(payload) == "decisions":
            prompt = self.prompt_text(payload)
            listed = prompt.split("Slots: ", 1)[1].splitlines()[0].split(", ")
            rows = [
                dict(
                    slot=slot,
                    action="combine" if i == 0 else "ignore",
                    reason="fit",
                    note="use the other coordinate" if i == 0 else None,
                )
                for i, slot in enumerate(listed)
            ]
            return [responses.message({"decisions": rows})]
        step = responses.step(payload)
        if step == 0:
            # Each track writes its own code, or its offers would be repeats.
            code = "[5,5,4]" if "array 2" in self.prompt_text(payload) else "[5,5,3]"
            return [
                responses.patch(
                    1,
                    f"*** Begin Patch\n*** Update File: candidate.json\n@@\n-[0,0,0]\n+{code}\n*** End Patch\n",
                )
            ]
        return [responses.message({"summary": "moved", "change": "to the target"})]

    def test_failed_first_direction_does_not_end_the_run(self):
        seen = {"n": 0}

        def refuse(payload):
            if responses.role(payload) == "directions":
                seen["n"] += 1
                if seen["n"] == 1:
                    return 500, "high demand"
            return None

        with responses.serve(self.respond_demo, refuse=refuse) as server:
            cfg = offline(k=2, depth=1, rounds=1, schedule="off", model=MODEL, ordered=False)
            report = Run(self.root / "run", cfg, demo(), self.provider(server)).execute()
        self.assertNotEqual(report["stop"], "invalid_direction")
        self.assertEqual(report["stop"], "rounds")
        self.assertEqual(report["failed_attempts"], 0)
        self.assertEqual(report, audit(self.root / "run"))

    def test_usage_limit_pauses_after_the_first_refusal(self):
        def refuse(payload):
            if responses.role(payload) == "summary":
                return 429, "Rate limit"
            return None

        with responses.serve(self.respond_demo, refuse=refuse) as server:
            cfg = Config.profile("solo", rounds=2, model=MODEL, parallel=1)
            report = Run(self.root / "run", cfg, demo(), self.provider(server)).execute()
            worker_requests = [p for p in server.requests if responses.role(p) == "summary"]
        self.assertEqual(report["stop"], "paused")
        self.assertEqual(len(worker_requests), 1)
        self.assertEqual(report["trace"], [])
        self.assertEqual(audit(self.root / "run")["stop"], "paused")

    def test_error_responses_keep_their_class(self):
        """The classifier against what the installed CLI really prints, not against a copy of it."""
        answer = {}
        rejected = {"error": {"type": "invalid_request_error", "message": "Invalid schema", "code": "401"}}
        cases = [
            ((401, "Incorrect key"), "auth"),
            ((429, "Too many"), "limit"),
            ((400, rejected), "request"),
            ((413, "Too large"), "request"),
            ((500, "status 429, login quota 1403"), "transient"),
            ("drop", "transient"),
        ]
        work = Request("worker", "solo", 1, "Improve it.", {"candidate.json": "[0]"}, "candidate.json", True)
        with responses.serve(self.respond, refuse=lambda payload: answer["now"]) as server:
            provider = self.provider(server)
            for answer["now"], fault in cases:
                with self.subTest(answer["now"]):
                    server.requests.clear()
                    reply = provider.call(work, threading.Event())
                    self.assertEqual(len(server.requests), 1)
                    self.assertEqual((reply.fault, reply.refused), (fault, True), reply.diagnostic)
                    self.assertNotEqual(reply.error, "turn failed")

    def test_a_live_call_uses_the_login_and_is_sent_once(self):
        """The live settings with a made-up ChatGPT login. The sandbox allows only the local server."""
        claims = {"chatgpt_plan_type": "plus", "chatgpt_account_id": "a", "chatgpt_user_id": "u"}
        claims = {"email": "a@example.com", "exp": 9_999_999_999, "https://api.openai.com/auth": claims}
        parts = [base64.urlsafe_b64encode(json.dumps(part).encode()) for part in ({"alg": "none"}, claims)]
        token = ".".join([*(part.decode().rstrip("=") for part in parts), "x"])
        tokens = dict(id_token=token, access_token=token, refresh_token="x", account_id="a")
        saved = self.root / "auth.json"
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        saved.write_text(json.dumps(dict(auth_mode="chatgpt", tokens=tokens, last_refresh=now)))
        answer = {}

        def local(binary, root, auth, port):
            return sandbox(binary, root, auth=auth, port=port or server.server_port)

        refuse = dict(refuse=lambda payload: answer["now"], login=f"Bearer {token}")
        with responses.serve(self.respond, **refuse) as server:
            provider = self.provider(server)
            provider.port, provider.auth = None, saved
            with (
                patch("prismcore.providers.codex.CHATGPT", server.endpoint),
                patch("prismcore.providers.codex.sandbox", local),
            ):
                for answer["now"], fault in (
                    ((500, "busy"), "transient"),
                    ((429, "Too many"), "limit"),
                    ("drop", "transient"),
                    (None, ""),
                ):
                    with self.subTest(answer["now"]):
                        server.requests.clear()
                        reply = provider.call(Request("root", "", 0, "request"), threading.Event())
                        self.assertEqual((reply.fault, len(server.requests)), (fault, 1), reply.diagnostic)
        self.assertEqual(len(reply.body["directions"]), 2)

    def test_dropped_connection_is_retried_in_the_same_workspace(self):
        seen = []

        def drop(payload):
            # The first try edits the candidate. Its next request loses the connection.
            seen.append(self.prompt_text(payload))
            return "drop" if len(seen) == 2 else None

        def respond(payload):
            if len(seen) < 3:
                return self.respond_demo(payload)
            if responses.step(payload) == 0:
                return [responses.shell(1, "cat candidate.json")]
            self.assertIn("[5,5,3]", responses.outputs(payload)[0])
            return [responses.message({"summary": "kept", "change": "nothing more"})]

        with responses.serve(respond, refuse=drop) as server:
            cfg = Config.profile("solo", rounds=1, model=MODEL)
            report = Run(self.root / "run", cfg, demo(), self.provider(server)).execute()
        self.assertEqual((report["stop"], report["calls"]["worker"]), ("rounds", 2))
        # The second try is shown the file as the first one left it.
        self.assertEqual(["```\n[0,0,0]\n" in text for text in seen], [True, True, False, False])
        self.assertEqual(["```\n[5,5,3]\n" in text for text in seen], [False, False, True, True])
        self.assertEqual((report["winner"]["artifact"], report["winner"]["summary"]), ("[5,5,3]\n", "kept"))
        # The dropped call had generated a tool call, so it is charged by estimate.
        self.assertGreater(report["usage"]["estimated"], 0)
        self.assertEqual(report, audit(self.root / "run"))

    def test_outage_pauses_and_resume_finishes(self):
        mode = {"fail": False}

        def refuse(payload):
            if mode["fail"] and responses.role(payload) in ("summary", "decisions"):
                return 500, "high demand"
            return None

        with responses.serve(self.respond_demo, refuse=refuse) as server:
            cfg = offline(
                k=2,
                depth=1,
                rounds=3,
                schedule="rounds",
                levels={1: [1]},
                model=MODEL,
                ordered=False,
                outage=1,
            )
            path = self.root / "run"
            first = Run(
                path, cfg, demo(), self.provider(server), pause_when=lambda s: len(s.trace) >= 2
            ).execute()
            self.assertEqual(first["stop"], "paused")
            mode["fail"] = True
            paused = Run.resume(path, provider=self.provider(server)).execute()
            self.assertEqual(paused["stop"], "paused")
            self.assertEqual([row["id"] for row in paused["trace"]], [row["id"] for row in first["trace"]])
            mode["fail"] = False
            after = Run.resume(path, provider=self.provider(server)).execute()
        self.assertEqual(after["stop"], "rounds")
        self.assertTrue(after["decisions"])
        self.assertEqual(audit(path), after)
