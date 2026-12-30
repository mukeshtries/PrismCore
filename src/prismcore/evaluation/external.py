"""Run a task's trusted driver. The driver scores candidates and runs them only through the launcher."""

import hashlib
import subprocess
import sys
import tempfile
from pathlib import Path

from prismtrace.serialization import digest, encode, parse

from ..process import kill
from . import sandbox
from .scoring import Result, checked, failure


class External:
    """The evaluator a task defines: entry command, files, toolchain paths and per-instance limits."""

    def __init__(self, task, sources):
        spec = task.evaluator
        if spec is None or set(sources) != set(spec["files"]):
            raise ValueError("the task's evaluator files are missing")
        self.spec, self.name = spec, task.artifact
        self.sources = {name: Path(path).resolve() for name, path in sources.items()}
        self.files = {name: path.read_bytes() for name, path in self.sources.items()}
        if {name: hashlib.sha256(data).hexdigest() for name, data in self.files.items()} != spec["files"]:
            raise ValueError("the evaluator files differ from the task's recorded digests")
        self.limits = spec.get("limits")
        if self.limits and not sandbox.supported():
            raise ValueError("candidate processes require macOS sandbox-exec")
        launcher = Path(sandbox.__file__).resolve()
        self.identity = digest([spec, hashlib.sha256(launcher.read_bytes()).hexdigest()])
        self.launcher = None
        if self.limits:
            self.launcher = [sys.executable, str(launcher)]
            for name in ("time", "cpu", "memory"):
                self.launcher += [f"--{name}", str(self.limits[name])]
            for path in spec.get("toolchain", []):
                self.launcher += ["--read", path]

    def intact(self):
        try:
            return all(path.read_bytes() == self.files[name] for name, path in self.sources.items())
        except OSError:
            return False

    def score(self, artifact, instances):
        count = len(instances)
        if not self.intact():
            return failure("tampered", count, "evaluator files changed")
        with tempfile.TemporaryDirectory() as tmp:
            home, work = Path(tmp).resolve() / "evaluator", Path(tmp).resolve() / "work"
            work.mkdir()
            for name, data in self.files.items():
                (home / name).parent.mkdir(parents=True, exist_ok=True)
                (home / name).write_bytes(data)
            request = dict(
                artifact=artifact,
                name=self.name,
                instances=instances,
                limits=self.limits,
                sandbox=self.launcher,
                work=str(work),
            )
            with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
                with subprocess.Popen(
                    self.spec["entry"],
                    cwd=home,
                    stdin=subprocess.PIPE,
                    stdout=stdout,
                    stderr=stderr,
                    env={"HOME": tmp, "PATH": "/usr/bin:/bin"},
                    start_new_session=True,
                ) as proc:
                    proc.communicate(encode(request).encode())
                    leftover = kill(proc)
                stderr.seek(0)
                detail = stderr.read().decode(errors="replace")
                if leftover:
                    detail += "\nleftover evaluator processes were stopped"
                if not self.intact():
                    return failure("tampered", count, "evaluator files changed")
                if proc.returncode:
                    return failure("infrastructure", count, detail)
                stdout.seek(0)
                try:
                    data = parse(stdout.read())
                    if not isinstance(data, dict) or set(data) != {"status", "score", "feedback"}:
                        raise ValueError
                    return checked(Result(**data, diagnostic=detail), count)
                except (ValueError, TypeError, RecursionError):
                    return failure("invalid_output", count, detail)
