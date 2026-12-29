import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from prismcore.cli import backend
from prismcore.config import Config
from prismcore.evaluation.external import External
from prismcore.evaluation.task import demo
from prismcore.providers.codex import (
    Codex,
    check_features,
    check_login,
    check_tools,
    parse_events,
    restricted_catalog,
)
from prismcore.workers.protocol import schema
from prismcore.workers.worker import Request

STUB = r"""
import sys, json, os, pathlib
cfg = pathlib.Path(sys.argv[sys.argv.index('--output-schema') + 1])
assert json.loads(cfg.read_text())['required'] == ['directions']
assert not pathlib.Path('AGENTS.md').exists()
assert os.environ['HOME'] == os.getcwd() == os.environ['CODEX_HOME']
assert sys.stdin.read() == 'request'
assert '--no-subagents' in sys.argv
assert '--web-search' in sys.argv and 'disabled' in sys.argv
assert '--ephemeral' in sys.argv and '--ignore-user-config' in sys.argv
assert 'shell_tool' in sys.argv and 'unified_exec' not in sys.argv
assert '--sandbox' in sys.argv and 'read-only' in sys.argv
assert 'forced_login_method="chatgpt"' in sys.argv
assert 'model_provider="openai"' in sys.argv
assert not {'OPENAI_API_KEY', 'CODEX_API_KEY', 'CODEX_ACCESS_TOKEN'} & os.environ.keys()
with open(__file__ + '.log', 'a') as out:
    print(os.getcwd(), file=out)
print('{"type":"thread.started","thread_id":"example"}')
print('{"type":"turn.started"}')
print('{"type":"item.completed","item":{"type":"agent_message","text":"{}"}}')
print('{"type":"turn.completed","usage":{"input_tokens":20,"cached_input_tokens":5,"output_tokens":9,"reasoning_output_tokens":3}}')
"""

SCORER = r"""
import json, os, sys
data = json.load(sys.stdin)
assert 'OPENAI_API_KEY' not in os.environ
assert not os.path.exists('AGENTS.md')
assert set(data) == {'artifact','instances'}
rows = [dict(status="ok",score=1,feedback="ok") for x in data['instances']]
print(json.dumps(dict(status="ok",score=1,feedback=rows)))
"""


class Processes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.file = self.root / "stub.py"
        self.request = Request("root", "root", 0, {}, "request")
        self.cancel = threading.Event()

    def provider(self, code, timeout=2):
        self.file.write_text(code)
        return Codex(
            "test-model", "high", command=[sys.executable, str(self.file)], timeout=timeout, standin=True
        )

    def test_process_boundary_and_cleanup(self):
        provider = self.provider(STUB)
        with patch.dict(
            os.environ, OPENAI_API_KEY="dummy", CODEX_API_KEY="dummy", CODEX_ACCESS_TOKEN="dummy"
        ):
            for _ in range(2):
                response = provider.call(self.request, self.cancel)
                self.assertEqual(response.body, {}, response.error)
                self.assertEqual(response.turns[0]["cached_input_subset"], 5)
        paths = Path(str(self.file) + ".log").read_text().splitlines()
        self.assertEqual(len(set(paths)), 2)
        self.assertFalse(any(Path(p).exists() for p in paths))

    def test_malformed_no_retry(self):
        provider = self.provider(STUB + "\nprint('bad json')")
        response = provider.call(self.request, self.cancel)
        self.assertTrue(response.error)
        self.assertEqual(len(response.turns), 1)
        self.assertEqual(len(Path(str(self.file) + ".log").read_text().splitlines()), 1)

    def test_tool_event_and_missing_usage(self):
        events = '{"type":"item.started","item":{"type":"command_execution"}}'
        self.assertTrue(parse_events(events).violation)
        self.assertTrue(parse_events('{"type":"turn.completed","usage":{}}').error)
        self.assertTrue(parse_events('{"type":"thread.started"}').error)

    def test_transport_warning_is_not_tool_execution(self):
        events = (
            '{"type":"thread.started"}\n{"type":"turn.started"}\n'
            '{"type":"item.completed","item":{"type":"error","severity":"warning","message":"transport"}}\n'
            '{"type":"turn.failed","error":{"message":"routing failed"}}'
        )
        result = parse_events(events)
        self.assertTrue(result.error)
        self.assertFalse(result.violation)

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

    def test_cancel_and_timeout(self):
        provider = self.provider("import time\ntime.sleep(5)", timeout=0.1)
        self.assertTrue(provider.call(self.request, self.cancel).error)
        self.cancel.set()
        self.assertTrue(provider.call(self.request, self.cancel).refused)

    def test_fail_closed_preflight(self):
        with self.assertRaises(ValueError):
            Codex("model", "high", command=["/usr/bin/false"]).preflight()
        self.assertTrue(schema("worker")["additionalProperties"] is False)

    def test_chatgpt_only(self):
        cfg = Config.profile("solo", live=True, model="example")
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsInstance(backend(cfg), Codex)
        check_login("Logged in using ChatGPT\n")
        for status in ("Logged in using an API key", "Not logged in", "Logged in using ChatGPT\nAPI key"):
            with self.assertRaises(ValueError):
                check_login(status)

    def test_unified_exec_is_independent_of_the_shell_gate(self):
        from prismcore.providers.codex import DISABLED

        states = "\n".join(f"{name} stable false" for name in DISABLED) + "\nunified_exec stable true"
        check_features(states)
        for flag in ("shell_tool", "apps", "multi_agent_v2"):
            with self.assertRaises(ValueError):
                check_features(states.replace(f"{flag} stable false", f"{flag} stable true"))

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

    def test_live_usage_rejects_impossible_subsets(self):
        bad = STUB.replace('"cached_input_tokens":5', '"cached_input_tokens":21')
        result = self.provider(bad).call(self.request, self.cancel)
        self.assertTrue(result.error)
        self.assertIsNone(result.body)
        self.assertEqual(result.turns[0]["input"], 20)

    def test_model_catalog_limits_code_mode(self):
        import json

        original = {
            "slug": "example",
            "tool_mode": "code_mode_only",
            "shell_type": "unified_exec",
            "apply_patch_tool_type": "freeform",
            "experimental_supported_tools": ["clock"],
        }
        source = self.root / "models_cache.json"
        source.write_text(json.dumps({"models": [original]}))
        restricted = json.loads(restricted_catalog(self.root, "example"))["models"][0]
        self.assertEqual(restricted["tool_mode"], "direct")
        self.assertEqual(restricted["shell_type"], "disabled")
        self.assertIsNone(restricted["apply_patch_tool_type"])
        self.assertEqual(restricted["experimental_supported_tools"], [])
        self.assertEqual(json.loads(source.read_text())["models"][0], original)
        with self.assertRaises(ValueError):
            restricted_catalog(self.root, "unknown")

    def test_private_login_and_workspace(self):
        from subprocess import CompletedProcess

        provider = Codex("example", "low")
        provider.binary = Path("/usr/bin/false")
        provider.auth = self.root / "saved-login"
        provider.catalog = "{}"
        session = self.root / "session"
        session.mkdir()
        with patch(
            "prismcore.providers.codex.subprocess.run",
            return_value=CompletedProcess([], 0, "Logged in using ChatGPT", ""),
        ):
            _, env, work, _ = provider.session(session)
        self.assertEqual(list(work.iterdir()), [])
        self.assertNotEqual(work, Path(env["CODEX_HOME"]))
        self.assertEqual((Path(env["CODEX_HOME"]) / "auth.json").readlink(), provider.auth)
        self.assertEqual(set(env), {"HOME", "CODEX_HOME", "TMPDIR", "PATH", "SSL_CERT_FILE"})
        self.assertEqual(env["SSL_CERT_FILE"], "/private/etc/ssl/cert.pem")

    def test_unexpected_workspace_file_invalidates_response(self):
        response = self.provider(STUB + "\npathlib.Path('extra').touch()").call(self.request, self.cancel)
        self.assertTrue(response.violation)
        self.assertTrue(response.error)
        self.assertEqual(response.turns[0]["output"], 9)

    def external(self, code, timeout=2):
        self.file.write_text(code)
        return External(self.file, timeout=timeout)

    def test_external_checker_and_digest(self):
        scorer = self.external(SCORER)
        result = scorer.score("data", demo().training)
        self.assertEqual(result.status, "ok", result.diagnostic)
        self.file.write_text(SCORER + "\n# modified")
        self.assertEqual(scorer.score("data", demo().training).status, "isolation")

    def test_external_timeouts_and_output(self):
        for code, outcome in [
            ("import time\ntime.sleep(5)", "timeout"),
            ("print('invalid')", "invalid_output"),
            ("raise RuntimeError", "crash"),
        ]:
            scorer = self.external(code, 0.15)
            self.assertEqual(scorer.score("data", demo().training).status, outcome)

    def test_external_isolation(self):
        outside = self.root / "out"
        code = f"""
import socket
try:
    socket.create_connection(('127.0.0.1', 1), timeout=.1)
except PermissionError:
    pass
else:
    raise RuntimeError("network not blocked")
try:
    open({str(outside)!r}, 'w')
except PermissionError:
    pass
else:
    raise RuntimeError("write not blocked")
"""
        scorer = self.external(code + SCORER)
        result = scorer.score("data", demo().training)
        self.assertEqual(result.status, "ok", result.diagnostic)
        self.assertFalse(outside.exists())

    def test_out_of_scope_write(self):
        scorer = self.external("open('extra', 'w').close()\n" + SCORER)
        self.assertEqual(scorer.score("data", demo().training).status, "isolation")
