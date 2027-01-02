"""Append-only, hash-linked records and content-addressed objects."""

import fcntl
import hashlib
import os
import threading
from contextlib import contextmanager
from pathlib import Path

from .serialization import digest, encode, parse


class Store:
    def __init__(self, path, create=False):
        self.path = Path(path).resolve()
        self.blobs = self.path / "blobs"
        self.tails = {}
        self.blob_lock = threading.RLock()
        if create:
            self.path.mkdir(mode=0o700, parents=True)
            self.blobs.mkdir(mode=0o700)
            for name in ("events", "journal"):
                (self.path / name).touch(mode=0o600)
        if not self.blobs.is_dir():
            raise ValueError("missing run store")

    @contextmanager
    def lock(self, shared=False):
        with (self.path / "events").open("rb") as file:
            try:
                fcntl.flock(file, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError("run is active") from exc
            yield

    def put(self, value):
        data = encode(value).encode()
        key = hashlib.sha256(data).hexdigest()
        path = self.blobs / key
        with self.blob_lock:
            if not path.exists():
                with path.open("xb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            elif path.read_bytes() != data:
                raise ValueError("damaged blob")
        return key

    def get(self, key):
        if not isinstance(key, str) or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            raise ValueError("bad blob key")
        data = (self.blobs / key).read_bytes()
        if hashlib.sha256(data).hexdigest() != key:
            raise ValueError(f"damaged blob {key}")
        return parse(data)

    def holds(self, key):
        return (self.blobs / key).is_file()

    def read(self, name="events"):
        previous = None
        rows = []
        with (self.path / name).open("rb") as stream:
            for seq, line in enumerate(stream, 1):
                row = parse(line)
                checksum = row.pop("hash")
                if (
                    not line.endswith(b"\n")
                    or row["seq"] != seq
                    or row["prev"] != previous
                    or checksum != digest(row)
                ):
                    raise ValueError(f"broken {name} sequence at {seq}")
                previous = checksum
                rows.append((row["op"], self.get(row["data"])))
        self.tails[name] = (len(rows), previous)
        return rows

    def append(self, op, data, name="events"):
        if name not in self.tails:
            self.read(name)
        seq, prev = self.tails[name]
        row = dict(seq=seq + 1, op=op, prev=prev, data=self.put(data))
        row["hash"] = digest(row)
        with (self.path / name).open("ab") as stream:
            stream.write(encode(row).encode() + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        self.tails[name] = (seq + 1, row["hash"])
        return seq + 1
