"""Watching a workspace: every version, the final state, retries, kills and failures."""

import contextlib
import io
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from prismtrace import capture, trace
from prismtrace.capture import Tracer

GIVEN = {"code.py": "start\n", "context/feedback.json": "{}"}


def eventually(condition):
    deadline = time.monotonic() + 10
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("the watcher did not see the change")
        time.sleep(0.01)


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run_path = Path(tmp.name).resolve() / "run"
        self.work = self.run_path / "work"
        self.work.mkdir(parents=True)
        self.tracer = Tracer(self.run_path, lambda: 42)

    def fill(self):
        for name, text in GIVEN.items():
            (self.work / name).parent.mkdir(exist_ok=True)
            (self.work / name).write_text(text)

    def watch(self, call="1-1", number=1, tracer=None):
        labels = {"call": call, "try": number, "track": "1", "round": 1}
        return (tracer or self.tracer).watch(self.work, dict(GIVEN), "code.py", "ideas.md", labels)

    def rows(self, op):
        return [row for name, row in trace.read(self.run_path) if name == op]

    def text(self, key):
        return key and trace.content(self.run_path, key)

    def versions(self, path="code.py"):
        return [(r["state"], self.text(r["content"])) for r in self.rows("version") if r["path"] == path]

    def write(self, name, text):
        """Write a file and wait until that version has been recorded."""
        (self.work / name).write_text(text)
        eventually(lambda: self.versions(name)[-1:] == [("saved", text)])


class Versions(Case):
    def test_every_version_and_the_final_state(self):
        with self.watch():
            self.fill()
            self.write("ideas.md", "idea A\n")
            self.write("code.py", "first\n")
            self.write("code.py", "second\n")
            (self.work / "notes").mkdir()
            self.write("notes/try.txt", "scratch\n")
            self.write("code.py", "first\n")
            # Too late for the watcher. The final look finds it.
            (self.work / "code.py").write_text("last\n")
        self.assertEqual(
            self.versions(), [("saved", t) for t in ("first\n", "second\n", "first\n", "last\n")]
        )
        kinds = {row["path"]: row["kind"] for row in self.rows("version")}
        self.assertEqual(kinds, {"ideas.md": "ideas", "code.py": "candidate", "notes/try.txt": "scratch"})
        (final,) = self.rows("final")
        self.assertEqual(self.text(final["candidate"]), "last\n")
        self.assertEqual(self.text(final["ideas"]), "idea A\n")
        self.assertEqual(set(final["files"]), {"ideas.md", "notes/try.txt"})
        for row in self.rows("version") + [final]:
            self.assertEqual(
                (row["call"], row["try"], row["track"], row["round"], row["tokens"]), ("1-1", 1, "1", 1, 42)
            )

    def test_the_final_state_of_an_untouched_candidate_is_saved(self):
        with self.watch():
            self.fill()
        self.assertEqual(self.rows("version"), [])
        self.assertEqual(self.text(self.rows("final")[0]["candidate"]), "start\n")

    def test_what_is_skipped(self):
        outside = self.run_path / "secret.txt"
        outside.write_text("secret")
        with self.watch():
            self.fill()
            for folder in (".tmp", "__pycache__", "sub/__pycache__", "sub"):
                (self.work / folder).mkdir(parents=True, exist_ok=True)
                (self.work / folder / "file.txt").write_text("text")
            (self.work / "image.bin").write_bytes(b"a\0b")
            (self.work / "latin.txt").write_bytes(b"\xff\xfe\xfd")
            (self.work / "link.txt").symlink_to(outside)
            (self.work / "linked").symlink_to(self.run_path)
            os.mkfifo(self.work / "pipe")
        self.assertEqual([row["path"] for row in self.rows("version")], ["sub/file.txt"])
        self.assertEqual(list(self.rows("final")[0]["files"]), ["sub/file.txt"])

    def test_changed_inputs_and_deletions(self):
        with self.watch():
            self.fill()
            self.write("context/feedback.json", "changed")
            self.write("scratch.py", "x")
            (self.work / "scratch.py").unlink()
            eventually(lambda: self.versions("scratch.py")[-1] == ("deleted", None))
            (self.work / "code.py").unlink()
        self.assertEqual(self.versions("context/feedback.json"), [("saved", "changed")])
        self.assertEqual(self.versions(), [("deleted", None)])
        final = self.rows("final")[0]
        self.assertIsNone(final["candidate"])
        self.assertEqual(list(final["files"]), ["context/feedback.json"])

    def test_files_still_arriving_are_not_versions(self):
        with self.watch():
            (self.work / "code.py").write_text("sta")
            time.sleep(4 * capture.INTERVAL)
            self.fill()
            time.sleep(4 * capture.INTERVAL)
        self.assertEqual(self.rows("version"), [])

    def test_a_call_that_never_got_its_files(self):
        with self.watch():
            pass
        self.assertEqual(self.rows("version"), [])
        self.assertIsNone(self.rows("final")[0]["candidate"])

    def test_large_scratch_files_are_noted_and_large_candidates_saved(self):
        with patch.object(capture, "SCRATCH_BYTES", 10):
            for number in (1, 2):
                with self.watch(number=number):
                    self.fill()
                    (self.work / "code.py").write_text("c" * 100)
                    if number == 1:
                        (self.work / "log.txt").write_text("l" * 100)
        (large,) = [row for row in self.rows("version") if row["path"] == "log.txt"]
        self.assertEqual((large["state"], large["content"], large["bytes"]), ("too_large", None, 100))
        self.assertEqual(self.versions()[-1], ("saved", "c" * 100))
        self.assertEqual(self.rows("final")[0]["files"], {"log.txt": None})

    def test_a_file_emptied_to_be_rewritten_is_not_a_version(self):
        labels = {"call": "1-1", "try": 1, "track": "1", "round": 1}
        watch = capture.Watch(self.tracer, self.work, GIVEN, "code.py", "ideas.md", labels)
        self.fill()
        watch.update()
        code = self.work / "code.py"
        code.write_text("")
        watch.update()
        code.write_text("new\n")
        watch.update()
        self.assertEqual(self.versions(), [("saved", "new\n")])
        # A file that stays empty is a version, and so is one that ends empty.
        code.write_text("")
        watch.update()
        watch.update()
        self.assertEqual(self.versions()[1:], [("saved", "")])
        code.write_text("again\n")
        watch.update()
        code.write_text("")
        watch.finish()
        self.assertEqual(self.versions()[2:], [("saved", "again\n"), ("saved", "")])

    def test_parallel_calls_do_not_mix(self):
        def saved(n):
            return [self.text(r["content"]) for r in self.rows("version") if r["call"] == f"1-{n}"]

        def worker(n):
            work = self.run_path / f"work-{n}"
            work.mkdir()
            labels = {"call": f"1-{n}", "try": 1, "track": str(n), "round": 1}
            with self.tracer.watch(work, {"code.py": "start"}, "code.py", "ideas.md", labels):
                for step in range(4):
                    text = f"{n}:{step}"
                    (work / "code.py").write_text(text)
                    eventually(lambda: saved(n)[-1:] == [text])

        threads = [threading.Thread(target=worker, args=[n]) for n in range(9)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        for n in range(9):
            self.assertEqual(saved(n), [f"{n}:{step}" for step in range(4)])


class Tries(Case):
    def test_a_retry_records_only_what_is_new(self):
        with self.watch():
            self.fill()
            self.write("ideas.md", "idea\n")
            self.write("code.py", "one\n")
        with self.watch(number=2):
            self.write("code.py", "two\n")
        rows = [(row["try"], row["path"], self.text(row["content"])) for row in self.rows("version")]
        self.assertEqual(rows, [(1, "ideas.md", "idea\n"), (1, "code.py", "one\n"), (2, "code.py", "two\n")])
        self.assertEqual([row["try"] for row in self.rows("final")], [1, 2])
        # The second try kept the ideas of the first.
        self.assertEqual(self.text(self.rows("final")[1]["ideas"]), "idea\n")

    def test_a_killed_try_is_completed_by_the_next(self):
        with self.watch():
            self.fill()
            self.write("code.py", "one\n")
        # As a kill leaves it: no final record, and an edit that no look has seen.
        path = self.run_path / trace.STREAM
        path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-1]))
        (self.work / "code.py").write_text("unseen\n")
        resumed = Tracer(self.run_path)
        with self.watch(number=2, tracer=resumed):
            (self.work / "code.py").write_text("two\n")
        rows = [(row["try"], self.text(row["content"])) for row in self.rows("version")]
        self.assertEqual(rows, [(1, "one\n"), (1, "unseen\n"), (2, "two\n")])
        finals = [(row["try"], self.text(row["candidate"])) for row in self.rows("final")]
        self.assertEqual(finals, [(1, "unseen\n"), (2, "two\n")])


class Failures(Case):
    def quiet(self):
        return contextlib.redirect_stderr(io.StringIO())

    def test_the_block_runs_and_its_own_error_passes_through(self):
        for target in ("append", "put"):
            with self.subTest(target), patch.object(trace.Trace, target, side_effect=OSError("disk full")):
                with self.quiet() as said:
                    with self.watch():
                        self.fill()
                        (self.work / "code.py").write_text(target)
                        time.sleep(3 * capture.INTERVAL)
                    with self.tracer.scoring("e"):
                        pass
                    with self.assertRaisesRegex(KeyError, "provider"), self.watch():
                        raise KeyError("provider")
                self.assertLessEqual(said.getvalue().count("disk full"), 1)
        self.tracer.reported.clear()

    def test_the_watcher_recovers_from_a_failed_write(self):
        real, failing = trace.Trace.append, threading.Event()

        def append(stream, *args):
            if failing.is_set():
                raise OSError("disk full")
            return real(stream, *args)

        with patch.object(trace.Trace, "append", append), self.quiet():
            with self.watch():
                self.fill()
                failing.set()
                (self.work / "code.py").write_text("kept\n")
                time.sleep(3 * capture.INTERVAL)
                failing.clear()
                eventually(lambda: self.versions() == [("saved", "kept\n")])

    def test_an_unusable_trace_disables_recording(self):
        (self.run_path / trace.STREAM).write_text("not a trace\nat all\n")
        with self.quiet() as said:
            tracer = Tracer(self.run_path)
            with self.watch(tracer=tracer), tracer.scoring("e"):
                self.fill()
        self.assertIn("damaged", said.getvalue())
        self.assertEqual((self.run_path / trace.STREAM).read_text(), "not a trace\nat all\n")

    def test_scoring_times(self):
        with self.tracer.scoring("proposal-1-1"):
            time.sleep(0.05)
        (start,), (end,) = self.rows("scoring"), self.rows("scored")
        self.assertEqual((start["evaluation"], end["evaluation"]), ("proposal-1-1",) * 2)
        self.assertGreaterEqual(end["time"] - start["time"], 0.04)


if __name__ == "__main__":
    unittest.main()
