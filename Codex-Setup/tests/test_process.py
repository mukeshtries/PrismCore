import sys
import tempfile
import threading
import unittest
from pathlib import Path

from searchkit.codex import Codex, parse_events
from searchkit.external import External
from searchkit.task import demo
from searchkit.worker import Request, schema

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
