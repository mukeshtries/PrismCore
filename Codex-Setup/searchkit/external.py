"""Run a trusted Python checker on inert text. No executable candidate interface."""

import hashlib
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from .storage import digest
from .task import Result, checked, failure
from .worker import encode, fields, parse

RUNNER = """
import resource
for name, limit in [('RLIMIT_CPU', 2), ('RLIMIT_FSIZE', 1048576), ('RLIMIT_NOFILE', 32)]:
    resource.setrlimit(getattr(resource, name), (limit, limit))
with open("checker.py", "rb") as source:
    code = compile(source.read(), "checker.py", "exec")
exec(code, {"__name__":"__main__", "__file__":"checker.py"})
"""


def sandbox(work):
    executable = Path(sys.executable).resolve()
    if sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").exists():
        raise ValueError("external checkers require macOS sandbox-exec")
    framework = Path(sys.base_prefix).resolve() / "Resources/Python.app/Contents/MacOS/Python"
    if framework.exists():
        executable = framework
    roots = [
        work,
        Path(sys.base_prefix).resolve(),
        executable.parent,
        Path("/usr/lib"),
        Path("/System/Library"),
        Path("/private/var/db/timezone"),
        Path("/opt/homebrew/opt"),
    ]
    reads = " ".join(f"(subpath {encode(str(p))})" for p in roots)
    policy = f"""(version 1)
    (deny default)
    (allow process-exec (literal {encode(str(executable))}))
    (allow sysctl-read)
    (allow file-read-metadata)
    (allow file-read* {reads} (literal "/") (literal "/dev/null") (literal "/dev/urandom"))
    (allow file-write* (subpath {encode(str(work))}) (literal "/dev/null"))
    (allow mach-lookup (global-name "com.apple.system.logger"))
    """
    return ["/usr/bin/sandbox-exec", "-p", policy, str(executable), "-I", "-S", "-B", "-c", RUNNER]


def kill(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return False
    return True


class External:
    def __init__(self, source, timeout=3):
        self.source = Path(source).resolve()
        self.code = self.source.read_bytes()
        if not 0 < timeout <= 60 or len(self.code) > 65536:
            raise ValueError("checker limit exceeded")
        self.timeout = timeout
        self.identity = digest([hashlib.sha256(self.code).hexdigest(), timeout, RUNNER])
        sandbox(Path(tempfile.gettempdir()).resolve())

    def intact(self):
        try:
            return self.source.read_bytes() == self.code
        except OSError:
            return False

    def score(self, artifact, instances):
        count = len(instances)
        if not self.intact():
            return failure("isolation", count, "checker changed")
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            (work / "checker.py").write_bytes(self.code)
            payload = encode(dict(artifact=artifact, instances=instances)).encode()
            if len(payload) > 1048576:
                return failure("infrastructure", count, "checker input too large")
            with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
                with subprocess.Popen(
                    sandbox(work),
                    cwd=work,
                    stdin=subprocess.PIPE,
                    stdout=stdout,
                    stderr=stderr,
                    env={"HOME": tmp, "PATH": "/usr/bin"},
                    start_new_session=True,
                ) as proc:
                    status = "ok"
                    try:
                        proc.communicate(payload, timeout=self.timeout)
                    except subprocess.TimeoutExpired:
                        kill(proc)
                        proc.wait()
                        status = "timeout"
                    if kill(proc):
                        status = "isolation"
                stderr.seek(0)
                detail = stderr.read().decode(errors="replace")
                if (
                    not self.intact()
                    or {x.name for x in work.iterdir()} != {"checker.py"}
                    or (work / "checker.py").read_bytes() != self.code
                ):
                    return failure("isolation", count, "unexpected workspace or evaluator change")
                if status != "ok":
                    return failure(status, count, detail)
                if proc.returncode:
                    return failure("crash", count, detail)
                stdout.seek(0)
                try:
                    data = parse(stdout.read())
                    fields(data, ["status", "score", "feedback"])
                    return checked(Result(**data, diagnostic=detail), count)
                except (ValueError, TypeError, RecursionError):
                    return failure("invalid_output", count, detail)
