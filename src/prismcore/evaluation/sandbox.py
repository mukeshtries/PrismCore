"""Launcher for one untrusted candidate process. A trusted driver runs it as a standalone script.

    python sandbox.py --time S --cpu S --memory BYTES [--read PATH]... [--stdin FILE] --root DIR --report FILE
        -- command...

The command runs with DIR as its working directory. It can read and write DIR, read and execute the
--read paths, and reach nothing else: no other files, no network. FILE for --stdin may lie outside:
the command gets it already open, and no path to it. Every limit is passed in by the
caller, which takes it from the task. The outcome is written to FILE as JSON.
"""

import argparse
import json
import math
import os
import resource
import signal
import subprocess
import sys
import time
from pathlib import Path

# What a dynamically linked program needs to start on macOS. Not part of any task.
LOADER = ("/usr/lib", "/System/Library", "/private/var/db/timezone")
DEVICES = ("/", "/dev/null", "/dev/urandom", "/dev/random")


def supported():
    return sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file()


def policy(root, reads):
    def quote(path):
        return json.dumps(str(path))

    roots = " ".join(f"(subpath {quote(p)})" for p in [root, *reads])
    loader = " ".join(f"(subpath {quote(p)})" for p in LOADER)
    devices = " ".join(f"(literal {quote(p)})" for p in DEVICES)
    return f"""(version 1)
    (deny default)
    (allow process-fork)
    (allow process-exec {roots})
    (allow sysctl-read)
    (allow file-read-metadata)
    (allow file-read* {roots} {loader} {devices})
    (allow file-write* (subpath {quote(root)}) (literal "/dev/null"))
    (allow mach-lookup (global-name "com.apple.system.logger"))
    """


def limit(name, value):
    """Apply one kernel limit. Returns whether the kernel accepted it."""
    try:
        resource.setrlimit(getattr(resource, name), (value, value))
        return True
    except (ValueError, OSError):
        return False


def run(command, root, reads, seconds, cpu, memory, stdin=os.devnull):
    if not supported():
        raise ValueError("candidate processes require macOS sandbox-exec")
    root = Path(root).resolve()
    reads = [Path(p).resolve() for p in reads]
    enforced = os.pipe()

    def restrict():
        limit("RLIMIT_CPU", math.ceil(cpu))
        limit("RLIMIT_CORE", 0)
        limit("RLIMIT_FSIZE", memory)  # No file a candidate writes may exceed its memory limit.
        os.write(enforced[1], b"1" if limit("RLIMIT_AS", memory) else b"0")

    with open(stdin, "rb") as source:
        start = time.monotonic()
        proc = subprocess.Popen(
            ["/usr/bin/sandbox-exec", "-p", policy(root, reads), *command],
            cwd=root,
            env={"HOME": str(root), "TMPDIR": str(root), "PATH": ""},
            stdin=source,
            start_new_session=True,
            preexec_fn=restrict,
        )
    os.close(enforced[1])
    status = "ok"
    try:
        proc.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        status = "timeout"
    try:
        os.killpg(proc.pid, signal.SIGKILL)
        leftover = status == "ok"
    except ProcessLookupError:
        leftover = False
    proc.wait()
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    peak = usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024)
    kernel = os.read(enforced[0], 1) == b"1"
    os.close(enforced[0])
    if status == "ok" and proc.returncode == -signal.SIGXCPU:
        status = "timeout"
    elif status == "ok" and peak > memory:
        status = "memory"
    elif status == "ok" and proc.returncode:
        status = "crash"
    return dict(
        status=status,
        returncode=proc.returncode,
        wall=time.monotonic() - start,
        cpu=usage.ru_utime + usage.ru_stime,
        peak_memory=peak,
        memory_limit="enforced by the kernel" if kernel else "checked after exit",
        leftover_processes=leftover,
    )


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    cli.add_argument("--root", required=True)
    cli.add_argument("--report", required=True)
    cli.add_argument("--read", action="append", default=[])
    cli.add_argument("--stdin", default=os.devnull)
    cli.add_argument("--time", type=float, required=True)
    cli.add_argument("--cpu", type=float, required=True)
    cli.add_argument("--memory", type=int, required=True)
    cli.add_argument("command", nargs="+")
    args = cli.parse_args(argv)
    report = run(args.command, args.root, args.read, args.time, args.cpu, args.memory, args.stdin)
    Path(args.report).write_text(json.dumps(report))


if __name__ == "__main__":
    main()
