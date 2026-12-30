"""Noninteractive Codex CLI adapter. It makes one try per call and never retries.

Direction calls are tool-free and run inside an outer sandbox. Agent calls work in a private
workspace, where Codex sandboxes each command with the `track` permission profile.
"""

import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from prismtrace.serialization import encode, parse

from ..process import kill
from ..workers.protocol import schema
from ..workers.protocol import text as one_line
from .base import Reply, collect, prepare, unstarted

# What an agent needs: the shell, reached through code mode by current models.
SHELL = ("shell_tool", "shell_snapshot", "code_mode", "code_mode_only", "code_mode_host")
DISABLED = (
    *SHELL,
    "apps",
    "plugins",
    "multi_agent_v2",
    "multi_agent",
    "browser_use",
    "computer_use",
    "remote_plugin",
    "request_permissions_tool",
    "skill_search",
    "goals",
    "hooks",
    "image_generation",
    "view_image",
    "sleep_tool",
    "tool_suggest",
    "auth_elicitation",
    "model_catalog_lookup",
    "pets",
    "pets_creation",
    "unbounded_connection_retries",
    "enable_request_compression",
    "default_mode_request_user_input",
)
AGENT_DISABLED = (*(name for name in DISABLED if name not in SHELL), "memories")
# What an agent may be offered: code mode, and two notes to a user who is not there.
AGENT_TOOLS = {"functions": {"exec", "wait", "request_user_input_async", "send_message_to_user_async"}}
# What code mode may reach. The MCP resource tools list nothing: an agent call configures no server.
NESTED_TOOLS = {
    "exec_command",
    "write_stdin",
    "apply_patch",
    "clock__curr_time",
    "list_mcp_resources",
    "list_mcp_resource_templates",
    "read_mcp_resource",
}
NESTED = re.compile(r"^### `([^`]+)`", re.M)
EVENT_FIELDS = (
    "thread.started",
    "turn.started",
    "turn.completed",
    "item.completed",
    "agent_message",
    "command_execution",
    "file_change",
    "input_tokens",
    "output_tokens",
    "cached_input_tokens",
    "reasoning_output_tokens",
)
REQUIRED_FLAGS = (
    "--json",
    "--ephemeral",
    "--ignore-user-config",
    "--ignore-rules",
    "--output-schema",
    "--skip-git-repo-check",
    "--sandbox",
    "--cd",
    "--no-subagents",
    "--no-read-memories",
    "--web-search",
    "--disable",
    "--effort",
    "--model",
    "--strict-config",
)
USAGE = {
    "input_tokens": "input",
    "cached_input_tokens": "cached_input_subset",
    "output_tokens": "output",
    "reasoning_output_tokens": "reasoning_subset",
}


class LoginError(ValueError):
    """The saved login cannot be used."""


def check_login(status):
    if status.strip() != "Logged in using ChatGPT":
        raise LoginError("live use requires a saved ChatGPT login (codex login status)")


def check_features(output, disabled=DISABLED):
    # unified_exec selects the shell implementation. shell_tool gates its availability.
    off = {line.split()[0] for line in output.splitlines() if line.endswith("false")}
    if not set(disabled) <= off:
        raise ValueError(f"cannot disable required Codex tools: {sorted(set(disabled) - off)}")


def check_tools(payload):
    """Check both tool surfaces. The CLI's Plan-only question must also fail a runtime challenge."""
    if payload.get("tools", []) != [] or not isinstance(payload.get("input"), list):
        raise ValueError("Codex exposed tools")
    plan_only = False
    for item in payload["input"]:
        if item["type"] == "message":
            continue
        if item["type"] != "additional_tools":
            raise ValueError("unexpected Codex input item")
        for namespace in item["tools"]:
            tools = namespace.get("tools", [])
            if (
                plan_only
                or namespace.get("type") != "namespace"
                or namespace.get("name") != "message_user"
                or len(tools) != 1
                or tools[0].get("name") != "request_user_input"
                or tools[0].get("type") != "function"
                or "only available in Plan mode" not in tools[0].get("description", "")
            ):
                raise ValueError("Codex exposed additional tools")
            plan_only = True
    return plan_only


def check_agent_tools(payload):
    """An agent gets the shell through code mode and nothing else: no search, subagents, apps or plugins."""
    if payload.get("tools") or not isinstance(payload.get("input"), list):
        raise ValueError("Codex exposed unexpected agent tools")
    exposed, nested = {}, set()
    for item in payload["input"]:
        if item.get("type") != "additional_tools":
            continue
        for namespace in item["tools"]:
            if namespace.get("type") != "namespace":
                raise ValueError(f"Codex exposed an unexpected agent tool: {namespace.get('name')}")
            for tool in namespace.get("tools", []):
                exposed.setdefault(namespace.get("name"), set()).add(tool.get("name"))
                if (namespace.get("name"), tool.get("name")) == ("functions", "exec"):
                    # Code mode lists the tools a script can call in its own description.
                    nested.update(NESTED.findall(tool.get("description", "")))
    extra = {name: sorted(tools - AGENT_TOOLS.get(name, set())) for name, tools in exposed.items()}
    extra = {name: tools for name, tools in extra.items() if tools or name not in AGENT_TOOLS}
    if nested - NESTED_TOOLS:
        extra["code mode"] = sorted(nested - NESTED_TOOLS)
    if extra:
        raise ValueError(f"Codex exposed unexpected agent tools: {extra}")
    if "exec" not in exposed.get("functions", ()) or "exec_command" not in nested:
        raise ValueError("Codex did not expose the shell to the agent")


def parse_events(text, stderr="", code=0, interrupted=False):
    """Read the CLI's JSONL. Tool use is recorded, unknown events are logged, and usage is never judged."""
    reply = Reply(diagnostic=text + stderr)
    started = completed = turns_started = 0
    message = None
    finished = failed = malformed = generated = False
    problem = ""  # The CLI's last word on a turn that has not finished.
    unfinished = {}

    def record(item):
        event = {key: value for key, value in item.items() if key != "id"}
        if "aggregated_output" in event:
            event["output"] = event.pop("aggregated_output")
        reply.events.append(event)

    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            event = parse(line)
            kind = event["type"]
            if kind == "thread.started":
                started += 1
            elif kind == "turn.started":
                turns_started += 1
                finished = False
            elif kind == "turn.completed":
                completed += 1
                # The CLI reports a reconnection as an error and then carries on with the turn.
                finished, failed, problem = True, False, ""
                usage = event.get("usage")
                usage = usage if isinstance(usage, dict) else {}
                reply.turns.append({USAGE[k]: usage[k] for k in USAGE if k in usage})
            elif kind in ("turn.failed", "error"):
                failed = True
                problem = said(event.get("error") if kind == "turn.failed" else event) or problem
            elif kind in ("item.started", "item.updated", "item.completed"):
                item = event["item"]
                done = kind == "item.completed"
                if item["type"] == "error":
                    if item.get("severity") != "warning":
                        failed, problem = True, said(item) or problem
                    continue
                generated = True
                if item["type"] == "agent_message":
                    message = item["text"] if done else message
                elif item["type"] != "reasoning":
                    # A tool call, command or file change, or an item type this adapter has not seen.
                    unfinished.pop(item.get("id"), None)
                    if done:
                        record(item)
                    else:
                        unfinished[item.get("id")] = item
            else:
                reply.events.append(dict(type="unknown", event=kind))
        except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
            malformed = True
    for item in unfinished.values():
        record(item)
    # The estimator charges a turn that never reported usage.
    reply.turns.extend({} for _ in range(turns_started - completed))
    try:
        reply.body = parse(message) if message else None
    except (ValueError, TypeError, RecursionError):
        reply.body = None
    if interrupted:
        # What an interrupted call had used is unknown, so it is never treated as a free refusal.
        reply.error = reply.fault = "interrupted"
        return reply
    if malformed:
        reply.error = "malformed process output"
    elif failed:
        reply.error = "turn failed"
    elif not finished or started != 1:
        reply.error = "incomplete process output"
    elif not isinstance(reply.body, dict):
        reply.error = "unusable model output" if message else "the turn finished without a final message"
        reply.fault = "output"
        return reply
    elif code:
        reply.error = "process failed"
    if reply.error:
        reply.fault, reason = classify(problem, stderr)
        reply.error += f": {reason}" if reason else ""
        generated = generated or any(turn.get("input") or turn.get("output") for turn in reply.turns)
        # The CLI may open a turn and still generate nothing. That refusal costs nothing.
        if not generated:
            reply.refused = True
            reply.turns = []
    return reply


def said(error):
    """The message of one of the CLI's own error events, on one line."""
    return one_line(error.get("message")) if isinstance(error, dict) else ""


# Where the CLI states an HTTP status: after the word for it, or before its standard reason phrase.
STATUS = re.compile(
    r"\b(?:(?:status|code)(?: code)?\W{0,3}|http(?:/[\d.]+)? (?:error )?)([45]\d\d)\b|\b([45]\d\d) (?:"
    + "|".join(re.escape(status.phrase) for status in HTTPStatus if status >= 400)
    + r")\b",
    re.I,
)
STATUSES = {401: "auth", 403: "auth", 402: "limit", 429: "limit"}
STATUSES |= dict.fromkeys((408, 409, 425, *range(500, 600)), "transient")
# How the CLI opens a message about a response that ended early. The server's text may follow.
INCOMPLETE = re.compile(r"^(?:stream disconnected before completion: )?incomplete response returned", re.I)
DROPPED = re.compile(r"^(?:stream disconnected|reconnecting)", re.I)
# The CLI's wording for failures without a status, in order of precedence.
WORDING = [
    (fault, re.compile(pattern, re.I))
    for fault, pattern in (
        ("limit", r"usage limit|rate limit (?:exceeded|reached)|quota exceeded|insufficient_quota"),
        ("request", r"context (?:window|length)|context_length_exceeded|invalid prompt|flagged (?:for|as)\b"),
        ("request", r"invalid[_ ]request"),
        ("auth", r"not logged in|unauthorized|login is (?:required|unavailable)|(?:log|sign) in again"),
    )
]


def stated(text):
    """The failure class that one line from the CLI states, or None."""
    if INCOMPLETE.search(text):
        return "request"
    if DROPPED.search(text):
        return "transient"
    status = STATUS.search(text)
    if status:
        return STATUSES.get(int(status[1] or status[2]), "request")
    return next((fault for fault, pattern in WORDING if pattern.search(text)), None)


def is_object(text):
    try:
        return isinstance(parse(text), dict)
    except (ValueError, TypeError, RecursionError):
        return False


def classify(problem, stderr):
    """The class and reason of a failed call, from the CLI's own error event or else its stderr.

    Nothing else in the transcript is read: command output, messages, ids and usage may hold any text.
    """
    if problem:
        # The CLI prints the body of a 400 response as it is, and no other body on its own.
        return "request" if is_object(problem) else stated(problem) or "transient", problem
    lines = [one_line(text) for text in reversed(stderr.splitlines()) if text.strip()]
    for text in lines:
        if stated(text):
            return stated(text), text
    return "transient", lines[0] if lines else ""


def catalog_entry(home, model):
    data = parse((home / "models_cache.json").read_text())
    matches = [m for m in data["models"] if m["slug"] == model]
    if len(matches) != 1:
        raise ValueError("model missing from the saved Codex catalog")
    entry = matches[0]
    entry.update(
        include_skills_usage_instructions=False,
        include_plugin_usage_instructions=False,
        include_apps_usage_instructions=False,
    )
    return entry


def restricted_catalog(home, model):
    # Pin the installed model, dropping capabilities that would otherwise expose Code Mode.
    entry = catalog_entry(home, model)
    entry.update(
        tool_mode="direct",
        shell_type="disabled",
        apply_patch_tool_type=None,
        experimental_supported_tools=[],
        supports_search_tool=False,
    )
    return encode({"models": [entry]})


def agent_catalog(home, model):
    # Pin the installed model as it is. An agent keeps its shell.
    return encode({"models": [catalog_entry(home, model)]})


def track_profile(toolchain):
    """The permission profile Codex applies to each agent command.

    Read access to the platform minimum and the task's toolchain, write access to the workspace
    only, no shared temporary directory and no network.
    """
    entries = ['":minimal"="read"', '":slash_tmp"="none"']
    entries += [f'{encode(str(path))}="read"' for path in toolchain]
    entries.append('":workspace_roots"={"."="write"}')
    return [
        "-c",
        "permissions.track.filesystem={" + ",".join(entries) + "}",
        "-c",
        "permissions.track.network.enabled=false",
    ]


def loopback(endpoint):
    """The port of a local stand-in endpoint. Anything else could reach a real model."""
    url = urlsplit(endpoint)
    if url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port or url.path != "/v1":
        raise ValueError("a stand-in endpoint must be http://127.0.0.1:PORT/v1")
    return url.port


def sandbox(binary, root, auth=None, port=None):
    """Allow the native CLI to read only its own files and the saved login."""
    if sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").is_file():
        raise ValueError("live Codex requires macOS sandbox-exec")
    login = f"(literal {encode(str(auth))})" if auth else ""
    network = f'(remote ip "localhost:{port}")' if port else ""
    policy = f"""(version 1)
    (deny default)
    (allow process-exec (literal {encode(str(binary))}))
    (allow sysctl-read)
    (allow file-read-metadata)
    (allow file-read* (literal "/") (literal "/dev/null") (literal "/dev/urandom")
        (literal "/dev/random") (subpath "/usr/lib") (subpath "/System/Library")
        (subpath "/private/etc") (subpath "/private/var/db/timezone")
        (literal {encode(str(binary))}) (subpath {encode(str(root))}) {login})
    (allow file-write* (literal "/dev/null") (subpath {encode(str(root))}))
    (allow mach-lookup (global-name "com.apple.system.logger")
        (global-name "com.apple.system.opendirectoryd.libinfo")
        (global-name "com.apple.system.opendirectoryd.api")
        (global-name "com.apple.system.configuration.configd")
        (global-name "com.apple.networkd"))
    (allow network-outbound {network})
    """
    return ["/usr/bin/sandbox-exec", "-p", policy, str(binary)]


class ToolProbe(BaseHTTPRequestHandler):
    """Offline stand-in. Never receives a real prompt or credentials."""

    def log_message(self, *_):
        pass

    def do_POST(self):
        try:
            if self.path != "/v1/responses" or self.headers.get("Authorization"):
                raise ValueError("unexpected preflight request")
            payload = parse(self.rfile.read(int(self.headers["content-length"])))
            if self.server.agent:
                # One request shows what an agent is offered. Nothing is generated.
                self.server.requests += 1
                if self.server.requests != 1:
                    raise ValueError("unexpected preflight retry")
                check_agent_tools(payload)
                self.server.verified = True
                return self.send_error(400, "Offline tool check finished")
            if self.server.requests == 1:
                # The only permitted tool round trip is our own deliberately rejected challenge.
                call, refused = payload["input"][-2:]
                if (
                    call.get("type") != "function_call"
                    or call.get("call_id") != "call_1"
                    or refused.get("type") != "function_call_output"
                    or refused.get("call_id") != "call_1"
                    or refused.get("output") != "request_user_input is unavailable in Default mode"
                ):
                    raise ValueError("interactive tool was available")
                payload["input"] = payload["input"][:-2]
            plan_only = check_tools(payload)
            self.server.requests += 1
            if self.server.requests == 1 and plan_only:
                # A visible Plan-only descriptor is safe only if Default mode refuses it.
                question = {
                    "header": "Check",
                    "id": "probe",
                    "question": "Continue?",
                    "options": [
                        {"label": "Yes", "description": "Continue"},
                        {"label": "No", "description": "Stop"},
                    ],
                }
                item = dict(
                    type="function_call",
                    namespace="message_user",
                    name="request_user_input",
                    id="fc_1",
                    call_id="call_1",
                    arguments=encode({"questions": [question]}),
                    status="completed",
                )
                events = [
                    dict(type="response.created", response={"id": "probe"}),
                    dict(type="response.output_item.done", item=item),
                    dict(
                        type="response.completed",
                        response={
                            "id": "probe",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    ),
                ]
                body = "".join("data: " + encode(event) + "\n\n" for event in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.server.requests != 1 and not (self.server.requests == 2 and plan_only):
                raise ValueError("unexpected preflight retry")
            self.server.verified = True
        except (ValueError, KeyError, TypeError, RecursionError, AttributeError) as problem:
            self.server.failed = str(problem) or "unexpected preflight request"
        # Terminate the local probe without generating a model result.
        self.send_error(400, "Offline tool check finished")


class Codex:
    """`toolchain` and `check` come from the task: read-only paths and a command that must run.

    `endpoint` points the real CLI at a local stand-in Responses server. No login is used and no
    model is reached, so such a provider counts as simulated.
    """

    def __init__(self, model, effort, command=None, toolchain=(), check=None, endpoint=None):
        self.command = command or [shutil.which("codex") or "codex"]
        self.model, self.effort = model, effort
        self.toolchain = [str(path) for path in toolchain]
        self.check = check
        self.port = loopback(endpoint) if endpoint else None
        self.simulated = self.port is not None
        self.identity = "codex-cli"
        self.ready = False
        self.home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()

    @staticmethod
    def flags(features):
        return [arg for feature in features for arg in ("--disable", feature)]

    def env(self, work, private, agent=False):
        """The environment of one try. `private` holds what belongs to it and sits outside the workspace."""
        home = private / "cli"
        home.mkdir(mode=0o700)
        if agent:
            # Agent commands can write only inside the workspace, so their temporary files live there.
            scratch = work / ".tmp"
            folders = [str(Path(p) / "bin") for p in self.toolchain if (Path(p) / "bin").is_dir()]
            env = dict(
                HOME=str(work),
                TMPDIR=str(scratch),
                TMPPREFIX=str(scratch / "zsh"),  # zsh uses this, not TMPDIR, for heredocs.
                PATH=":".join([*folders, "/usr/bin", "/bin"]),
            )
        else:
            # The outer sandbox cannot query the user's keychain. Use macOS's public CA bundle for TLS.
            scratch = private / "tmp"
            env = dict(
                HOME=str(private),
                TMPDIR=str(scratch),
                PATH="/usr/bin:/bin",
                SSL_CERT_FILE="/private/etc/ssl/cert.pem",
            )
        scratch.mkdir(mode=0o700, exist_ok=True)
        return dict(env, CODEX_HOME=str(home))

    @contextmanager
    def session(self, root, role, agent, port=None):
        """Set up one try of a call: its command line, environment and workspace.

        Only the workspace belongs to the assignment and outlives the try. The CLI home, login link,
        schema and catalog are in a new directory each time, so nothing an earlier try left can matter.
        A local endpoint and the saved login share every step except the login itself.
        """
        root = Path(root).resolve()
        work = root / "work"
        work.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="try-", dir=root, ignore_cleanup_errors=True) as private:
            private = Path(private)
            env = self.env(work, private, agent)
            # Outside the workspace, where an agent cannot change them.
            path, catalog = private / "schema.json", private / "catalog.json"
            path.write_text(encode(schema(role)))
            catalog.write_text(self.catalogs[agent])
            port = port or self.port
            auth = None if port else self.auth
            cmd = [str(self.binary)] if agent else sandbox(self.binary, root, auth=auth, port=port)
            if auth:
                # Only the CLI reads the saved credential. The permission profile gives agent
                # commands no access to the CLI's home.
                (Path(env["CODEX_HOME"]) / "auth.json").symlink_to(auth)
                self.verify_login(cmd, work, env)
            yield [*cmd, *self.command_line(path, catalog, port, work if agent else None)], env, work

    @staticmethod
    def verify_login(cmd, work, env):
        status = subprocess.run(
            [*cmd, "--no-daemon", "-c", 'cli_auth_credentials_store="file"', "login", "status"],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
        )
        if status.returncode:
            raise LoginError("saved Codex login is unavailable")
        check_login(status.stdout + status.stderr)

    def command_line(self, path, catalog=None, port=None, work=None):
        args = [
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
            "--model",
            self.model,
            "--effort",
            self.effort,
            "--output-schema",
            str(path),
        ]
        if work:
            # No --sandbox here: it would replace the permission profile.
            args += ["--cd", str(work), *self.flags(AGENT_DISABLED)]
            args += ["-c", 'default_permissions="track"', *track_profile(self.toolchain)]
        else:
            args += ["--sandbox", "read-only", *self.flags(DISABLED)]
        args += [
            "-c",
            'approval_policy="never"',
            "-c",
            "project_doc_max_bytes=0",
            "-c",
            "skills.bundled.enabled=false",
            "-c",
            'forced_login_method="chatgpt"',
            "-c",
            'cli_auth_credentials_store="file"',
        ]
        if catalog:
            args += ["-c", f"model_catalog_json={encode(str(catalog))}"]
        if port:
            # A credential-free local endpoint: the preflight probe or a stand-in server.
            args += [
                "-c",
                'model_provider="probe"',
                "-c",
                'model_providers.probe={name="probe",wire_api="responses",requires_openai_auth=false,'
                f'base_url="http://127.0.0.1:{port}/v1",request_max_retries=0,stream_max_retries=0}}',
            ]
        else:
            args += ["-c", 'model_provider="openai"']
        return [*args, "-"]

    def verify_tools(self, agent=False):
        """Run the exact command line against a local probe and inspect the tools it offers."""
        with tempfile.TemporaryDirectory() as root, HTTPServer(("127.0.0.1", 0), ToolProbe) as server:
            server.requests, server.agent = 0, agent
            server.verified = server.failed = False
            thread = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
            )
            thread.start()
            try:
                role = "worker" if agent else "root"
                with self.session(root, role, agent, server.server_port) as (cmd, env, work):
                    result = subprocess.run(
                        cmd, cwd=work, env=env, input="Offline tool check", capture_output=True, text=True
                    )
            finally:
                server.shutdown()
                thread.join()
            if (
                not server.verified
                or server.failed
                or result.returncode == 0
                or "turn.failed" not in result.stdout
            ):
                kind = "agent" if agent else "tool-free"
                detail = f": {server.failed}" if server.failed else ""
                raise ValueError(f"could not verify {kind} Codex execution{detail}")

    def verify_profile(self):
        """Run the `track` profile itself before any token is spent."""
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as listener:
            root = Path(tmp).resolve()
            work = root / "work"
            work.mkdir()
            env = self.env(work, root, agent=True)
            private = Path(env["CODEX_HOME"]) / "private.txt"
            private.write_text("private")
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(0)
            connect = ["/usr/bin/nc", "-z", "127.0.0.1", str(listener.getsockname()[1])]

            def connected():
                try:
                    listener.accept()[0].close()
                    return True
                except BlockingIOError:
                    return False

            def inside(*command):
                args = [str(self.binary), "sandbox", "-P", "track", "-C", str(work)]
                args += [*track_profile(self.toolchain), "--", *command]
                try:
                    return subprocess.run(args, cwd=work, env=env, capture_output=True, text=True)
                except OSError as exc:
                    raise ValueError("Codex sandbox preflight failed") from exc

            def fail(problem, result=None):
                detail = f": {(result.stderr or result.stdout).strip()}" if result else ""
                raise ValueError(f"the track permission profile {problem}{detail}")

            result = inside("/bin/sh", "-c", "echo written > probe.txt && /bin/cat probe.txt")
            if result.returncode or result.stdout.strip() != "written":
                fail("cannot write inside the workspace", result)
            (work / "probe.txt").unlink()
            if Path("/bin/zsh").exists():
                # zsh, the macOS default, writes each heredoc to a temporary file first.
                result = inside("/bin/zsh", "-c", "cat > heredoc.txt <<'EOF'\nwritten\nEOF")
                file = work / "heredoc.txt"
                if result.returncode or not file.is_file() or file.read_text() != "written\n":
                    fail("cannot write a file with a zsh heredoc inside the workspace", result)
                file.unlink()
            # head -c 0 opens a file without reading it, so nothing private is ever printed.
            hidden = [private] + ([self.auth] if self.port is None else [])
            for path in hidden:
                if inside("/usr/bin/head", "-c", "0", str(path)).returncode == 0:
                    fail(f"can read outside the workspace ({path.name} in the Codex home)")
            if inside("/bin/ls", "/tmp").returncode == 0:
                fail("can read the shared /tmp directory")
            # The same connection must succeed outside the sandbox, or the check below proves nothing.
            if subprocess.run(connect, capture_output=True).returncode or not connected():
                raise ValueError("cannot run the network check (/usr/bin/nc)")
            if inside(*connect).returncode == 0 or connected():
                fail("allows network connections")
            if self.check:
                result = inside(*self.check)
                if result.returncode:
                    fail(f"cannot run the task's toolchain ({' '.join(self.check)})", result)

    def preflight(self):
        """Check the saved account, installed CLI, tool exposure and sandbox without a live call."""
        self.ready = False
        binary = Path(self.command[0]).resolve()
        if binary.suffix == ".js":
            vendor = binary.parents[1] / "node_modules" / "@openai"
            choices = list(vendor.glob("codex-*/vendor/*/bin/codex"))
            if len(choices) != 1:
                raise ValueError("cannot identify installed native Codex binary")
            binary = choices[0]
        with tempfile.TemporaryDirectory() as tmp:
            env = self.env(Path(tmp), Path(tmp).resolve())

            def probe(*args):
                try:
                    result = subprocess.run(
                        [str(binary), *args], cwd=tmp, env=env, check=True, capture_output=True, text=True
                    )
                    return result.stdout
                except (OSError, subprocess.SubprocessError) as exc:
                    raise ValueError("Codex CLI preflight failed") from exc

            version = probe("--version").strip()
            help_text = probe("--no-daemon", "exec", "--help")
            if not version.startswith("codex-cli ") or not all(flag in help_text for flag in REQUIRED_FLAGS):
                raise ValueError("unsupported Codex CLI flags")
            check_features(probe(*self.flags(DISABLED), "features", "list"))
            check_features(probe(*self.flags(AGENT_DISABLED), "features", "list"), AGENT_DISABLED)
            try:
                data = binary.read_bytes()
            except OSError as exc:
                raise ValueError("cannot inspect Codex JSONL fields") from exc
            if not all(field.encode() in data for field in EVENT_FIELDS):
                raise ValueError("unsupported Codex JSONL vocabulary")
            self.binary = binary
            self.auth = self.home / "auth.json"
            if self.port is None and (not self.auth.is_file() or self.auth.is_symlink()):
                raise ValueError("saved file-based ChatGPT authentication required")
            self.catalogs = {
                False: restricted_catalog(self.home, self.model),
                True: agent_catalog(self.home, self.model),
            }
            self.verify_tools()
            self.verify_tools(agent=True)
            self.verify_profile()
            for role, agent in (("root", False), ("worker", True)):
                with tempfile.TemporaryDirectory() as root, self.session(root, role, agent):
                    pass
            self.identity = version
            self.ready = True
            return version

    def call(self, request, cancel, root=None):
        if not self.ready:
            raise ValueError("preflight required")
        if cancel.is_set():
            return unstarted(request, root, error="cancelled", refused=True, fault="interrupted")
        if root is None:
            with tempfile.TemporaryDirectory() as root:
                return self.attempt(request, cancel, root)
        return self.attempt(request, cancel, root)

    def attempt(self, request, cancel, root):
        try:
            with self.session(root, request.role, request.agent) as (args, env, work):
                prepare(request, work)
                start = time.monotonic()
                stdout, stderr, code, interrupted = self.execute(args, env, work, request.prompt, cancel)
                reply = parse_events(stdout, stderr, code, interrupted)
                reply.duration = time.monotonic() - start
                reply.workspace = str(work)
                if request.artifact:
                    reply.artifact, reply.artifact_error = collect(request, work)
                return reply
        except LoginError as problem:
            return unstarted(request, root, error=str(problem), refused=True, fault="auth")

    @staticmethod
    def execute(args, env, work, prompt, cancel):
        # A file, not a pipe: after a timeout, communicate() may never send the rest of its input.
        with tempfile.TemporaryFile() as stdin:
            stdin.write(prompt.encode())
            stdin.seek(0)
            proc = subprocess.Popen(
                args,
                cwd=work,
                env=env,
                stdin=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        with proc:
            interrupted = False
            while True:
                try:
                    stdout, stderr = proc.communicate(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    # The run decides when a call ends. The adapter has no time limit of its own.
                    if cancel.is_set():
                        interrupted = True
                        kill(proc)
                        stdout, stderr = proc.communicate()
                        break
            kill(proc)
            return (
                stdout.decode(errors="replace"),
                stderr.decode(errors="replace"),
                proc.returncode,
                interrupted,
            )
