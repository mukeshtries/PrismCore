"""The `trace` stream: what a run saw that its event log and journal do not record.

It has its own file and its own content directory. The event log, the journal and `blobs/` never
depend on it, so a damaged or missing trace cannot affect replay, resume, fork or audit.

Each line is one hash-linked JSON record. File contents are stored once per digest in `trace_blobs/`
as a JSON string, and records refer to them by digest.
"""

import hashlib
import os
import shutil
import threading
from pathlib import Path

from .serialization import digest, encode, parse

STREAM = "trace"
CONTENT = "trace_blobs"


def scan(path):
    """The valid prefix of a stream: its rows, its size in bytes, its last hash, and what follows it.

    The remainder is None for a complete stream, "torn" when only the last line is damaged, which is
    what a killed process leaves behind, and "damaged" for anything else.
    """
    rows, size, previous = [], 0, None
    path = Path(path)
    lines = path.read_bytes().splitlines(keepends=True) if path.exists() else []
    for number, line in enumerate(lines, 1):
        try:
            row = parse(line)
            checksum = row.pop("hash")
            valid = (
                line.endswith(b"\n")
                and row["seq"] == number
                and row["prev"] == previous
                and checksum == digest(row)
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            valid = False
        if not valid:
            return rows, size, previous, "torn" if number == len(lines) else "damaged"
        rows.append((row["op"], row["data"]))
        size += len(line)
        previous = checksum
    return rows, size, previous, None


class Trace:
    """The only writer of a run's trace. Safe to use from several threads."""

    def __init__(self, run):
        run = Path(run)
        self.path, self.content = run / STREAM, run / CONTENT
        self.lock = threading.Lock()
        self.rows, self.size, self.tail, rest = scan(self.path)
        if rest == "damaged":
            raise ValueError("the trace is damaged and was left as it is")
        self.content.mkdir(mode=0o700, exist_ok=True)
        self.path.touch(mode=0o600)
        if rest == "torn":
            os.truncate(self.path, self.size)

    def append(self, op, data, contents=()):
        """Store the contents first and then the record, so a record never refers to a missing file."""
        with self.lock:
            for text in contents:
                self.put(text)
            row = dict(seq=len(self.rows) + 1, op=op, prev=self.tail, data=data)
            row["hash"] = digest(row)
            line = encode(row).encode() + b"\n"
            try:
                with self.path.open("ab") as stream:
                    stream.write(line)
            except OSError:
                # A partial line would make every later record unreadable.
                os.truncate(self.path, self.size)
                raise
            self.rows.append((op, data))
            self.size += len(line)
            self.tail = row["hash"]

    def put(self, text):
        path = self.content / digest(text)
        if not path.exists():
            # Written beside its final name and renamed, so a kill cannot leave half a file.
            partial = path.with_suffix(".partial")
            partial.write_bytes(encode(text).encode())
            partial.replace(path)


def read(run):
    """The readable records of a run's trace, oldest first. None when the run has no trace."""
    path = Path(run) / STREAM
    return scan(path)[0] if path.exists() else None


def content(run, key):
    """The text a record refers to."""
    data = (Path(run) / CONTENT / key).read_bytes()
    if hashlib.sha256(data).hexdigest() != key:
        raise ValueError(f"damaged trace content {key}")
    return parse(data)


def copy(run, destination):
    """Give a fork its parent's trace. A parent without one has nothing to copy."""
    run, destination = Path(run), Path(destination)
    if (run / STREAM).exists():
        shutil.copytree(run / CONTENT, destination / CONTENT, dirs_exist_ok=True)
        shutil.copyfile(run / STREAM, destination / STREAM)
