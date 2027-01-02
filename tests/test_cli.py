import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from prismcore.cli import pausing
from prismcore.runtime.engine import audit
from tests import EXAMPLES


class Cli(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "run"

    def cli(self, *args, status=0):
        proc = subprocess.run([sys.executable, "-m", "prismcore", *args], text=True, capture_output=True)
        self.assertEqual(proc.returncode, status, proc.stderr)
        return json.loads(proc.stdout) if status == 0 else proc.stderr

    def test_commands(self):
        preview = self.cli("preview", "--tokens", "100000")
        calls = dict(recon=1, root=1, group=3)
        self.assertEqual(preview, dict(k=3, depth=2, tracks=9, calls=calls, tokens=100000))
        # A run needs no profile and no model: nine tracks with the fake one.
        result = self.cli("run", self.path, "--seed", "17", "--tokens", "15000")
        self.assertEqual((result["live"], result["stop"], len(result["actors"])), (False, "tokens", 14))
        self.assertEqual(result, self.cli("audit", self.path))
        self.assertEqual(result, self.cli("report", self.path))
        self.assertEqual({row["kind"] for row in result["trace"]}, {"explore", "optimize"})
        self.assertTrue(any(row["reference"] for row in result["trace"]))
        self.assertLess(result["winner"]["score"], result["winner"]["ancestry"]["initial"]["score"])
        self.assertTrue(any(row["score"] > result["winner"]["score"] for row in result["trace"]))
        self.assertEqual((self.path / "winner.txt").read_text(), result["winner"]["artifact"])

    def test_live_gates_and_errors(self):
        # A live run never falls back to the demo task.
        live = ("run", self.path, "--live", "--profile", "solo")
        self.assertIn("explicit task", self.cli(*live, "--model", "test", "--tokens", "3000", status=2))
        live += ("--task", str(EXAMPLES / "task.json"))
        self.assertIn("token budget", self.cli(*live, "--model", "test", status=2))
        self.assertIn("token budget", self.cli(*live, "--tokens", "3000", status=2))
        self.cli("run", self.path, "--k", "1", status=2)
        self.cli("run", self.path, "--tokens", "0", status=2)
        # Nor does it have a fallback for its own settings.
        live += ("--model", "test", "--tokens", "3000", "--backoff", "1", "--outage", "2")
        self.assertIn("reserve must be set", self.cli(*live, status=2))
        self.assertIn("max_response must be set", self.cli(*live, "--reserve", "500", status=2))
        live += ("--reserve", "500", "--max-response", "500")
        self.assertIn("call_failures must be set", self.cli(*live, status=2))
        self.assertFalse(self.path.exists())

    def test_there_is_one_version_and_one_limit(self):
        for profile in ("reference", "custom", "adaptive", "fork-flush", "offline"):
            self.assertIn("invalid choice", self.cli("run", self.path, "--profile", profile, status=2))
        help = subprocess.run(
            [sys.executable, "-m", "prismcore", "run", "--help"], text=True, capture_output=True
        ).stdout
        options = {word.strip("[],") for word in help.split() if word.strip("[").startswith("--")}
        gone = (
            "method schedule levels exchange no-directions recon no-recon round-steps call-timeout patience"
        )
        gone += " drafts rounds wall evaluations cost hard max-redirects"
        self.assertFalse(options & {f"--{name}" for name in gone.split()})
        self.assertIn("--tokens", options)
        self.assertFalse(self.path.exists())

    def test_fork_and_resume(self):
        first = self.cli("run", self.path, "--profile", "solo", "--tokens", "300")
        child = self.path.parent / "new"
        self.cli("fork", self.path, child, "--tokens", "200")
        result = self.cli("resume", child)
        self.assertEqual((result["stop"], result["calls"]["worker"]), ("tokens", 2))
        self.assertEqual(result["inherited"]["calls"]["worker"], first["calls"]["worker"])
        self.assertEqual(self.cli("audit", child), result)

    def test_external_task(self):
        result = self.cli(
            "run", self.path, "--profile", "solo", "--tokens", "350", "--task", EXAMPLES / "task.json"
        )
        self.assertEqual((result["stop"], result["calls"]["worker"]), ("tokens", 3))
        self.assertEqual(result, self.cli("audit", self.path))
        self.assertIsNotNone(result["winner"]["score"])


class Interrupt(unittest.TestCase):
    def test_an_interrupt_asks_for_a_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            before = signal.getsignal(signal.SIGINT)
            with pausing(Path(tmp)):
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(0.01)
            self.assertTrue((Path(tmp) / "pause").exists())
            self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_an_interrupted_command_ends_as_a_paused_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "run"
            code = (
                "import sys\n"
                "from prismcore import cli\n"
                "from prismcore.providers.base import Reply\n"
                "from prismcore.providers.scripted import Scripted\n"
                "def script(req, work, cancel):\n"
                "    if req.role == 'worker':\n"
                "        print('working', flush=True)\n"
                "        cancel.wait(30)\n"
                "        return Reply(error='interrupted', turns=[dict(input=10)])\n"
                "cli.backend = lambda config, task: Scripted(script=script)\n"
                "cli.main(['run', sys.argv[1], '--profile', 'solo', '--grace', '0'])\n"
            )
            proc = subprocess.Popen([sys.executable, "-c", code, path], stdout=subprocess.PIPE, text=True)
            self.assertEqual(proc.stdout.readline(), "working\n")
            proc.send_signal(signal.SIGINT)
            out, _ = proc.communicate(timeout=20)
            self.assertEqual((proc.returncode, json.loads(out)["stop"]), (0, "paused"))
            self.assertEqual(audit(path)["stop"], "paused")


if __name__ == "__main__":
    unittest.main()
