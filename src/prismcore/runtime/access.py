"""Observational access audit (paper A.7). It reads recorded commands and reports. It decides nothing."""

import os
import re
import shlex

URL = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s'\"<>|;)]+", re.IGNORECASE)
# An absolute, home-relative or parent-relative path, not one in the middle of a longer word.
PATH = re.compile(r"(?<![\w/.~-])(?:~[\w.-]*|\.\.)?(?:/[\w.+@%~-]+)+/?|(?<![\w/.~-])(?:~|\.\.)(?![\w.])")
DENIED = re.compile(
    r"operation not permitted|permission denied|denied by sandbox|blocked by network allowlist", re.IGNORECASE
)
SHELLS = ("sh", "bash", "zsh", "dash")
# Directories of the operating system's own commands, and devices every process may use.
SYSTEM = ("/bin", "/usr/bin", "/sbin", "/usr/sbin")
DEVICES = ("/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr", "/dev/tty", "/dev/urandom", "/dev/random")


def unwrap(command):
    """Codex runs a command as `shell -lc 'text'`. Audit the text the agent wrote."""
    try:
        words = shlex.split(command)
    except ValueError:
        return command
    if len(words) == 3 and os.path.basename(words[0]) in SHELLS and words[1] in ("-c", "-lc"):
        return unwrap(words[2])
    return command


def inside(path, roots):
    return any(path == root or path.startswith(root.rstrip("/") + "/") for root in roots)


def outside(command, workspace, allowed):
    """The paths and URLs a command names that lie outside its workspace and the task's toolchain."""
    text = unwrap(command)
    found = URL.findall(text)
    text = URL.sub(" ", text)
    for match in PATH.finditer(text):
        token = match[0]
        if token.startswith("~"):
            found.append(token)
            continue
        path = os.path.normpath(os.path.join(workspace, token))
        before = text[: match.start()].rstrip()
        leads = not before or before[-1] in "|;&({`" or before.endswith("$(")
        if inside(path, [workspace, *allowed]) or path in DEVICES or (leads and inside(path, SYSTEM)):
            continue
        found.append(token)
    return found


def finding(call, command, code, evidence):
    who = {key: call[key] for key in ("call", "actor", "role")}
    return who | dict(command=command, exit_code=code, evidence=evidence)


def audit(calls, allowed=()):
    """One finding per recorded command that tried to reach outside its workspace."""
    findings = []
    for call in calls:
        workspace = call["workspace"]
        for event in call["events"]:
            command, path = event.get("command"), event.get("path")
            if isinstance(path, str) and workspace:
                # A file tool names one path and runs no command.
                target = os.path.normpath(os.path.join(workspace, path))
                if inside(target, [workspace, *allowed]):
                    continue
                command, evidence = f"{event.get('type')} {path}", [f"names {path}"]
                findings.append(finding(call, command, None, evidence))
                continue
            if event.get("type") != "command_execution" or not isinstance(command, str):
                continue
            evidence = (
                [f"names {target}" for target in outside(command, workspace, allowed)] if workspace else []
            )
            output = event.get("output")
            if isinstance(output, str):
                evidence += [f"output: {line.strip()}" for line in output.splitlines() if DENIED.search(line)]
            if evidence:
                findings.append(finding(call, command, event.get("exit_code"), evidence))
    return findings
