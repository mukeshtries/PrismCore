"""Records code versions and scoring times while a run works. Nothing here may stop or change the run.

Every entry point catches its own failures, reports them on stderr and lets the run go on.
"""

import os
import stat
import sys
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from .serialization import digest
from .trace import Trace

# Seconds between two looks at a workspace. A version that lives shorter than this can be missed.
INTERVAL = 0.1
# A look that takes long is followed by a rest this many times as long, so a large workspace stays cheap.
REST = 4
# A scratch file above this size is recorded without its content. The candidate has no limit.
SCRATCH_BYTES = 8 * 1024 * 1024
SKIPPED = (".tmp", "__pycache__")


def mark(info):
    """What changes whenever a file is written or replaced."""
    return info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino


def look(root):
    """Every regular file under root, by relative path. Links are never followed."""
    found, folders = {}, [(root, "")]
    while folders:
        folder, prefix = folders.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name in SKIPPED:
                        continue
                    name = os.fsencode(prefix + entry.name).decode("utf-8", "replace")
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            folders.append((entry.path, name + "/"))
                        elif entry.is_file(follow_symlinks=False):
                            found[name] = entry.path, mark(entry.stat(follow_symlinks=False))
                    except OSError:
                        continue
        except OSError:
            # Removed or closed to us since it was listed.
            continue
    return found


def load(path):
    """A file's bytes, its mark, and whether it stayed the same while it was read."""
    # The agent owns this directory. Never follow a link it made or wait on a pipe.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    with open(os.open(path, flags), "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise OSError("not a regular file")
        data = stream.read()
        after = os.fstat(stream.fileno())
    return data, mark(after), mark(before) == mark(after)


def decoded(data):
    """The text of a file, or None for a binary one."""
    if b"\0" in data:
        return None
    try:
        return data.decode()
    except UnicodeDecodeError:
        return None


class Watch:
    """The files of one try of one worker call."""

    def __init__(self, tracer, work, given, artifact, ideas, labels):
        self.tracer, self.work, self.artifact, self.ideas = tracer, Path(work), artifact, ideas
        self.labels, self.texts = labels, given
        self.given = {path: digest(text) for path, text in given.items()}
        # The last recorded content of each path. The event log already holds the given files.
        self.current = dict(self.given)
        # Size and time of each file recorded without its content.
        self.large = {}
        self.marks = {}
        # Files that the last look found empty.
        self.empty = {}
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self.run, name="prismtrace", daemon=True)

    def kind(self, path):
        if path == self.artifact:
            return "candidate"
        if path == self.ideas:
            return "ideas"
        return "given" if path in self.given else "scratch"

    def begin(self):
        if self.labels["try"] > 1:
            self.recover()
        self.write("begin")
        self.thread.start()

    def recover(self):
        """Pick up what earlier tries of this call recorded, and record what a killed one could not."""
        last, final = None, True
        for op, row in list(self.tracer.trace.rows):
            if row.get("call") != self.labels["call"]:
                continue
            if op == "begin":
                last, final = row, False
            elif op == "version":
                self.note(row["path"], row["state"], row["content"], row["bytes"], row["modified"])
            elif op == "final":
                final = True
        if final:
            return
        # The run was killed during that try. Its workspace is still as it was left.
        labels = self.labels
        self.labels = {name: last[name] for name in labels}
        try:
            self.finish()
        finally:
            self.labels, self.marks = labels, {}

    def write(self, op, contents=(), **data):
        self.tracer.write(op, self.labels | data, contents)

    def run(self):
        wait = INTERVAL
        while not self.stopping.wait(wait):
            began = time.monotonic()
            with self.tracer.guarded():
                self.update()
            wait = max(INTERVAL, REST * (time.monotonic() - began))

    def update(self, final=False):
        """Record every file that changed since the last look."""
        found = look(self.work)
        for path, (place, seen) in sorted(found.items()):
            if self.marks.get(path) == seen:
                continue
            if path != self.artifact and seen[2] > SCRATCH_BYTES:
                if self.large.get(path) != (seen[2], seen[0]):
                    self.save(path, "too_large", None, seen)
                self.marks[path] = seen
                continue
            try:
                data, seen, stable = load(place)
            except OSError:
                continue
            if not final and (not stable or self.arriving(path, data)):
                # Still being written. The next look reads it again.
                continue
            if not final and not data and self.empty.get(path) != seen:
                # Rewriting a file empties it first. It counts as empty only if it stays so.
                self.empty[path] = seen
                continue
            text = decoded(data)
            if text is None:
                # A binary is skipped, and it is not the text that was there before.
                self.current[path] = None
            elif digest(text) != self.current.get(path):
                self.save(path, "saved", text, seen)
            self.marks[path] = seen
        gone = set(self.marks)
        if final and any(path in found for path in self.given):
            gone |= {path for path, key in self.current.items() if key is not None} | set(self.large)
        for path in sorted(gone - set(found)):
            if self.current.get(path) is not None or path in self.large:
                self.save(path, "deleted", None, None)
            self.marks.pop(path, None)

    def arriving(self, path, data):
        """Whether the provider is still writing this given file into a new workspace."""
        return (
            path in self.given
            and path not in self.marks
            and self.current[path] == self.given[path]
            and data != (whole := self.texts[path].encode())
            and whole.startswith(data)
        )

    def save(self, path, state, text, seen):
        key = None if text is None else digest(text)
        size, modified = (None, None) if seen is None else (seen[2], seen[0])
        self.write(
            "version",
            [] if text is None else [text],
            path=path,
            kind=self.kind(path),
            state=state,
            content=key,
            bytes=size,
            modified=modified,
        )
        self.note(path, state, key, size, modified)

    def note(self, path, state, key, size, modified):
        self.current[path] = key
        self.large.pop(path, None)
        if state == "too_large":
            self.large[path] = size, modified

    def finish(self):
        """The final state: the candidate, and every other text file that is not as it was given."""
        self.update(final=True)
        files = {
            path: key
            for path, key in self.current.items()
            if path != self.artifact and key is not None and key != self.given.get(path)
        }
        candidate = self.current.get(self.artifact) if self.artifact in self.marks else None
        # An unchanged candidate was never recorded as a version, so its content is stored here.
        unchanged = candidate is not None and candidate == self.given.get(self.artifact)
        self.write(
            "final",
            [self.texts[self.artifact]] if unchanged else [],
            candidate=candidate,
            ideas=self.current.get(self.ideas),
            files=files | dict.fromkeys(self.large),
        )

    def end(self):
        self.stopping.set()
        if self.thread.ident is not None:
            self.thread.join()
        self.finish()


class Tracer:
    """What a run uses to record. Without a usable trace every method does nothing.

    No method raises. A failure is reported once on stderr and the run goes on.
    """

    def __init__(self, run=None, tokens=lambda: None):
        self.trace, self.tokens, self.reported = None, tokens, set()
        if run is not None:
            with self.guarded():
                self.trace = Trace(run)

    @contextmanager
    def guarded(self):
        """Run a block whose failure must not reach the run."""
        try:
            yield
        except Exception as problem:
            text = f"prismtrace: {type(problem).__name__}: {problem}"
            if text not in self.reported:
                self.reported.add(text)
                with suppress(Exception):
                    print(text, file=sys.stderr, flush=True)

    def write(self, op, data, contents=()):
        self.trace.append(op, data | dict(time=time.time(), tokens=self.tokens()), contents)

    @contextmanager
    def watch(self, work, given, artifact, ideas, labels):
        """Record the versions of a workspace while the block runs. Labels name its call and try."""
        watch = None
        if self.trace is not None:
            with self.guarded():
                watch = Watch(self, work, given, artifact, ideas, labels)
                watch.begin()
        try:
            yield
        finally:
            if watch is not None:
                with self.guarded():
                    watch.end()

    @contextmanager
    def scoring(self, evaluation):
        """Record when an evaluation starts and ends. A start without an end was interrupted."""
        self.score("scoring", evaluation)
        try:
            yield
        finally:
            self.score("scored", evaluation)

    def score(self, op, evaluation):
        if self.trace is not None:
            with self.guarded():
                self.write(op, dict(evaluation=evaluation))
