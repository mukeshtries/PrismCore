"""Subprocess helpers."""

import os
import signal
import subprocess


def descendants(pid):
    """The process groups of every live process started, directly or not, by `pid`."""
    try:
        table = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,pgid=,stat="], capture_output=True, text=True)
    except OSError:
        # The process table cannot be read here. Only the process's own group can be stopped.
        return set()
    children, groups = {}, {}
    for line in table.stdout.splitlines():
        fields = line.split()
        if len(fields) == 4 and not fields[3].startswith("Z"):
            child, parent, group = map(int, fields[:3])
            children.setdefault(parent, []).append(child)
            groups[child] = group
    found, queue = set(), [pid]
    while queue:
        for child in children.get(queue.pop(), []):
            if child not in found:
                found.add(child)
                queue.append(child)
    return {groups[child] for child in found}


def signal_group(group, number):
    try:
        os.killpg(group, number)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def kill(proc):
    """Stop a process started in its own session, with everything it started. True if any was alive.

    An agent CLI runs each command in a process group of its own, so killing the CLI's group
    alone would leave a running command behind. The tree is read while the CLI is stopped and
    can start nothing new. A process that left its group and lost its parent is not found.
    """
    tried = {os.getpgrp(), proc.pid}
    try:
        if proc.poll() is None and signal_group(proc.pid, signal.SIGSTOP):
            while groups := descendants(proc.pid) - tried:
                for group in groups:
                    signal_group(group, signal.SIGKILL)
                tried |= groups
    finally:
        alive = signal_group(proc.pid, signal.SIGKILL)
    return alive
