import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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
        preview = self.cli("preview", "--profile", "reference", "--rounds", "12")
        self.assertEqual(preview["calls"], dict(root=1, group=3, worker=108, receiver=99))
        self.assertEqual(preview["expected_tokens"], "unknown")
        result = self.cli("run", self.path, "--seed", "17")
        self.assertEqual(result, self.cli("audit", self.path))
        self.assertEqual(result, self.cli("report", self.path))
        self.assertGreater(self.cli("preview", "--measured", self.path)["expected_tokens"], 0)
        self.assertGreater(result["cache_hits"], 0)
        self.assertTrue(any(row["reference"] for row in result["trace"]))
        self.assertTrue(
            any(row["score"] > result["winner"]["ancestry"]["initial"]["score"] for row in result["trace"])
        )
        self.assertEqual((self.path / "winner.txt").read_text(), result["winner"]["artifact"])

    def test_live_gates_and_errors(self):
        self.cli("run", self.path, "--live", "--model", "test", "--profile", "reference", status=2)
        self.cli("run", self.path, "--live", "--tokens", "3000", "--model", "test", status=2)
        self.cli("run", self.path, "--profile", "reference", "--k", "2", status=2)
        self.cli("run", self.path, "--rounds", "0", status=2)
        self.assertFalse(self.path.exists())

    def test_fork_and_resume(self):
        self.cli("run", self.path, "--profile", "solo", "--rounds", "1")
        child = self.path.parent / "new"
        self.cli("fork", self.path, child, "--rounds", "2", "--schedule", "off")
        result = self.cli("resume", child)
        self.assertEqual(result["calls"]["worker"], 1)
        self.assertEqual(result["inherited"]["calls"]["worker"], 1)
        self.assertEqual(self.cli("audit", child), result)

    def test_external_task(self):
        result = self.cli("run", self.path, "--profile", "solo", "--task", EXAMPLES / "task.json")
        self.assertEqual(result["stop"], "rounds")
        self.assertEqual(result["calls"]["worker"], 3)
        self.assertEqual(result, self.cli("audit", self.path))
        self.assertIsNotNone(result["winner"]["score"])

    def test_price_and_mode_specific_preview(self):
        self.cli("run", self.path, "--profile", "solo")
        preview = self.cli(
            "preview",
            "--profile",
            "solo",
            "--measured",
            self.path,
            "--prices",
            '{"input":0.01,"output":0.02,"cached_input":0.001}',
        )
        self.assertAlmostEqual(preview["expected_cost"], 4.5)
        live = self.cli(
            "preview",
            "--live",
            "--profile",
            "reference",
            "--model",
            "example",
            "--tokens",
            "10",
            "--measured",
            self.path,
        )
        self.assertEqual(live["expected_tokens"], "unknown")
