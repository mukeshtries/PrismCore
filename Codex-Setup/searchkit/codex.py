"""Noninteractive, tool-disabled Codex CLI adapter. No retry path."""

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from .external import kill
from .provider import Reply
from .worker import encode, parse, schema

DISABLED = (
    "shell_tool",
    "unified_exec",
    "apps",
    "plugins",
    "multi_agent_v2",
    "code_mode",
    "browser_use",
    "computer_use",
    "remote_plugin",
    "request_permissions_tool",
    "skill_search",
)
EVENT_FIELDS = (
    "thread.started",
    "turn.started",
    "turn.completed",
    "item.completed",
    "agent_message",
    "input_tokens",
    "output_tokens",
    "cached_input_tokens",
    "reasoning_output_tokens",
)


def parse_events(text):
    reply = Reply(diagnostic=text)
    started = completed = turns_started = 0
    message = None
    for line in text.splitlines():
        try:
            event = parse(line)
            kind = event["type"]
            if kind == "thread.started":
                started += 1
            elif kind == "turn.started":
                turns_started += 1
            elif kind == "turn.completed":
                completed += 1
                usage = event["usage"]
                names = {
                    "input_tokens": "input",
                    "cached_input_tokens": "cached_input_subset",
                    "output_tokens": "output",
                    "reasoning_output_tokens": "reasoning_subset",
                }
                turn = {names[k]: usage[k] for k in names if k in usage}
                reply.turns.append(turn)
                if any(type(turn.get(k)) is not int or turn[k] < 0 for k in names.values()):
                    reply.error = "incomplete usage"
            elif kind in ("item.started", "item.updated", "item.completed"):
                item = event["item"]
                if item["type"] not in ("reasoning", "agent_message"):
                    reply.violation = True
                    reply.error = "unexpected tool or command"
                elif kind == "item.completed" and item["type"] == "agent_message":
                    message = item["text"]
            else:
                reply.error = "unexpected process event"
        except (KeyError, ValueError, TypeError, RecursionError):
            reply.error = "malformed process output"
    if turns_started > completed:
        reply.turns.extend({} for _ in range(turns_started - completed))
        reply.error = "incomplete turn"
    if started != 1 or not completed or not message:
        reply.error = reply.error or "incomplete process output"
    if not reply.error:
        try:
            reply.body = parse(message)
        except (ValueError, TypeError, RecursionError):
            reply.error = "malformed response"
    return reply


class Codex:
    simulated = False

    def __init__(self, model, effort, command=None, timeout=300, standin=False):
        self.command = command or [shutil.which("codex") or "codex"]
        self.model, self.effort, self.timeout = model, effort, timeout
        self.identity = "codex-cli"
        self.ready = standin
        self.flags = [arg for feature in DISABLED for arg in ("--disable", feature)]

    def env(self, tmp):
        tmp = str(Path(tmp).resolve())
        return dict(HOME=tmp, CODEX_HOME=tmp, TMPDIR=tmp, PATH=os.environ.get("PATH", "/usr/bin"))

    def preflight(self):
        """Check the installed binary, feature switches and JSONL vocabulary offline."""
        with tempfile.TemporaryDirectory() as tmp:

            def probe(*args):
                try:
                    return subprocess.run(
                        [*self.command, *args],
                        cwd=tmp,
                        env=self.env(tmp),
                        check=True,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    ).stdout
                except (OSError, subprocess.SubprocessError) as exc:
                    raise ValueError("Codex CLI preflight failed") from exc

            version = probe("--version").strip()
            help_text = probe("--no-daemon", "exec", "--help")
            required = (
                "--json",
                "--ephemeral",
                "--ignore-user-config",
                "--ignore-rules",
                "--output-schema",
                "--skip-git-repo-check",
                "--sandbox",
                "--no-subagents",
                "--no-read-memories",
                "--web-search",
                "--disable",
                "--effort",
                "--model",
                "--strict-config",
            )
            if not version.startswith("codex-cli ") or not all(flag in help_text for flag in required):
                raise ValueError("unsupported Codex CLI flags")
            features = probe(*self.flags, "features", "list")
            off = {line.split()[0] for line in features.splitlines() if line.endswith("false")}
            binary = Path(self.command[0]).resolve()
            if binary.suffix == ".js":
                vendor = binary.parents[1] / "node_modules" / "@openai"
                choices = list(vendor.glob("codex-*/vendor/*/bin/codex"))
                if len(choices) != 1:
                    raise ValueError("cannot identify installed native Codex binary")
                binary = choices[0]
            try:
                data = binary.read_bytes()
            except OSError as exc:
                raise ValueError("cannot inspect Codex JSONL fields") from exc
            if not all(field.encode() in data for field in EVENT_FIELDS):
                raise ValueError("unsupported Codex JSONL vocabulary")
            if not set(DISABLED) <= off:
                raise ValueError(
                    f"{version} cannot disable required Codex tools: {sorted(set(DISABLED) - off)}"
                )
            self.identity = version
            self.ready = True
            return version

    def call(self, request, cancel):
        if not self.ready:
            raise ValueError("preflight required")
        if cancel.is_set():
            return Reply(error="cancelled", refused=True)
        with tempfile.TemporaryDirectory() as tmp:
            env = self.env(tmp)
            if "OPENAI_API_KEY" in os.environ:
                env["OPENAI_API_KEY"] = os.environ["OPENAI_API_KEY"]
            path = Path(tmp) / "schema.json"
            path.write_text(encode(schema(request.role)))
            args = [
                *self.command,
                "--no-daemon",
                "exec",
                "--json",
                "--ephemeral",
                "--skip-git-repo-check",
                "--ignore-user-config",
                "--ignore-rules",
                "--strict-config",
                "--no-read-memories",
                "--no-subagents",
                "--web-search",
                "disabled",
                "--sandbox",
                "read-only",
                "--model",
                self.model,
                "--effort",
                self.effort,
                "--output-schema",
                str(path),
                *self.flags,
                "-",
            ]
            start = time.monotonic()
            with subprocess.Popen(
                args,
                cwd=tmp,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            ) as proc:
                payload = request.prompt.encode()
                interrupted = False
                while True:
                    try:
                        stdout, stderr = proc.communicate(payload, timeout=0.1)
                        break
                    except subprocess.TimeoutExpired:
                        payload = None
                        if cancel.is_set() or time.monotonic() - start >= self.timeout:
                            interrupted = True
                            kill(proc)
                            stdout, stderr = proc.communicate(timeout=1)
                            break
                reply = parse_events(stdout.decode(errors="replace"))
                reply.diagnostic += stderr.decode(errors="replace")
                reply.duration = time.monotonic() - start
                if interrupted or proc.returncode:
                    reply.error = "interrupted" if interrupted else "process failed"
                if kill(proc) or not path.is_file() or path.read_text() != encode(schema(request.role)):
                    reply.violation = True
                    reply.error = "unexpected process or schema change"
                return reply
