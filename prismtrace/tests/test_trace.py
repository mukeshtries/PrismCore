"""The trace stream: its hash chain, its contents, and what survives threads, kills and damage."""

import tempfile
import threading
import unittest
from pathlib import Path

from prismtrace import trace
from prismtrace.serialization import digest
from prismtrace.trace import Trace


class Stream(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run_path = Path(tmp.name) / "run"
        self.run_path.mkdir()

    def test_contents_are_stored_once_and_read_back(self):
        stream = Trace(self.run_path)
        for text in ("one\n", "two é\n", "one\n"):
            stream.append("version", dict(content=digest(text)), [text])
        rows = trace.read(self.run_path)
        self.assertEqual(
            [trace.content(self.run_path, row["content"]) for _, row in rows], ["one\n", "two é\n", "one\n"]
        )
        self.assertEqual(len(list((self.run_path / trace.CONTENT).iterdir())), 2)

    def test_parallel_writers_lose_nothing(self):
        stream, count = Trace(self.run_path), 40
        barrier = threading.Barrier(8)

        def writer(name):
            barrier.wait()
            for n in range(count):
                text = f"{name}:{n}"
                stream.append("version", dict(writer=name, n=n, content=digest(text)), [text])

        threads = [threading.Thread(target=writer, args=[name]) for name in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        rows = trace.read(self.run_path)
        self.assertEqual(len(rows), 8 * count)
        for name in range(8):
            # Every record is there once, and each writer's records kept their order.
            self.assertEqual([row["n"] for _, row in rows if row["writer"] == name], list(range(count)))
        for _, row in rows:
            self.assertEqual(trace.content(self.run_path, row["content"]), "{writer}:{n}".format_map(row))

    def test_a_line_cut_by_a_kill_is_dropped_and_writing_continues(self):
        stream = Trace(self.run_path)
        for n in range(3):
            stream.append("row", dict(n=n))
        path = self.run_path / trace.STREAM
        path.write_bytes(path.read_bytes()[:-20])
        self.assertEqual([row["n"] for _, row in trace.read(self.run_path)], [0, 1])
        Trace(self.run_path).append("row", dict(n=3))
        self.assertEqual([row["n"] for _, row in trace.read(self.run_path)], [0, 1, 3])
        self.assertIsNone(trace.scan(path)[3])

    def test_damage_inside_the_stream_is_left_alone(self):
        stream = Trace(self.run_path)
        for n in range(3):
            stream.append("row", dict(n=n))
        path = self.run_path / trace.STREAM
        damaged = path.read_bytes().replace(b'"n":1', b'"n":7')
        path.write_bytes(damaged)
        with self.assertRaisesRegex(ValueError, "damaged"):
            Trace(self.run_path)
        self.assertEqual(path.read_bytes(), damaged)
        self.assertEqual([row["n"] for _, row in trace.read(self.run_path)], [0])

    def test_a_run_without_a_trace(self):
        self.assertIsNone(trace.read(self.run_path))
        trace.copy(self.run_path, self.run_path / "child")
        self.assertFalse((self.run_path / "child").exists())


class Independence(unittest.TestCase):
    def test_prismtrace_never_imports_prismcore(self):
        for path in Path(trace.__file__).parent.glob("*.py"):
            for line in path.read_text().splitlines():
                if line.lstrip().startswith(("import ", "from ")):
                    self.assertNotIn("prismcore", line, path.name)


if __name__ == "__main__":
    unittest.main()
