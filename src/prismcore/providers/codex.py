"""Noninteractive, tool-disabled Codex CLI adapter. No retry path."""

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from ..process import kill
from ..serialization import encode, parse
from ..workers.protocol import schema
from .base import Reply

DISABLED = (
    "shell_tool",
    "shell_snapshot",
    "apps",
    "plugins",
    "multi_agent_v2",
    "multi_agent",
    "code_mode",
    "code_mode_only",
    "code_mode_host",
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


def check_login(status):
    if status.strip() != "Logged in using ChatGPT":
        raise ValueError("live use requires a saved ChatGPT login (codex login status)")


def check_features(output):
    # unified_exec selects the shell implementation. shell_tool gates its availability.
    off = {line.split()[0] for line in output.splitlines() if line.endswith("false")}
    if not set(DISABLED) <= off:
        raise ValueError(f"cannot disable required Codex tools: {sorted(set(DISABLED) - off)}")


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
                elif turn["cached_input_subset"] > turn["input"] or turn["reasoning_subset"] > turn["output"]:
                    reply.error = "invalid token subsets"
            elif kind in ("item.started", "item.updated", "item.completed"):
                item = event["item"]
                if kind == "item.completed" and item["type"] == "error" and item.get("severity") == "warning":
                    continue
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
    if started != 1 or completed != turns_started or not completed or not message:
        reply.error = reply.error or "incomplete process output"
    if not reply.error:
        try:
            reply.body = parse(message)
        except (ValueError, TypeError, RecursionError):
            reply.error = "malformed response"
    return reply


def restricted_catalog(home, model):
    # Pin the installed model, dropping capabilities that would otherwise expose Code Mode.
    data = parse((home / "models_cache.json").read_text())
    matches = [m for m in data["models"] if m["slug"] == model]
    if len(matches) != 1:
        raise ValueError("model missing from the saved Codex catalog")
    entry = matches[0]
    entry.update(
        tool_mode="direct",
        shell_type="disabled",
        apply_patch_tool_type=None,
        experimental_supported_tools=[],
        supports_search_tool=False,
        include_skills_usage_instructions=False,
        include_plugin_usage_instructions=False,
        include_apps_usage_instructions=False,
    )
    return encode({"models": [entry]})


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
        except (ValueError, KeyError, TypeError, RecursionError, AttributeError):
            self.server.failed = True
        # Terminate the local probe without generating a model result.
        self.send_error(400, "Offline tool check finished")


class Codex:
    simulated = False

    def __init__(self, model, effort, command=None, timeout=300, standin=False):
        self.command = command or [shutil.which("codex") or "codex"]
        self.model, self.effort, self.timeout = model, effort, timeout
        self.identity = "codex-cli"
        self.ready = standin
        self.standin = standin
        self.flags = [arg for feature in DISABLED for arg in ("--disable", feature)]
        self.home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()

    def env(self, tmp):
        root = Path(tmp).resolve()
        if self.standin:
            return dict(HOME=str(root), CODEX_HOME=str(root), TMPDIR=str(root), PATH="/usr/bin:/bin")
        for name in ("cli", "work", "tmp"):
            (root / name).mkdir(mode=0o700, exist_ok=True)
        # The sandbox cannot query the user's keychain. Use macOS's public CA bundle for TLS.
        return dict(
            HOME=str(root),
            CODEX_HOME=str(root / "cli"),
            TMPDIR=str(root / "tmp"),
            PATH="/usr/bin:/bin",
            SSL_CERT_FILE="/private/etc/ssl/cert.pem",
        )

    def command_line(self, path, catalog=None, port=None):
        args = [
            "--no-daemon",
            "exec",
            "--json",
            "--ephemeral",
            "--skip-git-repo-check",
            "--ignore-user-config",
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
            "-c",
            'approval_policy="never"',
            "-c",
            'forced_login_method="chatgpt"',
            "-c",
            'cli_auth_credentials_store="file"',
        ]
        if catalog:
            args += ["-c", f"model_catalog_json={encode(str(catalog))}"]
        if port:
            # Only used in the network-restricted, credential-free local preflight.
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

    def verify_tools(self):
        with tempfile.TemporaryDirectory() as tmp, HTTPServer(("127.0.0.1", 0), ToolProbe) as server:
            root = Path(tmp).resolve()
            env = self.env(root)
            path = root / "work" / "schema.json"
            path.write_text(encode(schema("root")))
            catalog = root / "catalog.json"
            catalog.write_text(self.catalog)
            server.requests = 0
            server.verified = server.failed = False
            thread = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
            )
            thread.start()
            try:
                cmd = sandbox(self.binary, root, port=server.server_port)
                cmd += self.command_line(path, catalog, port=server.server_port)
                result = subprocess.run(
                    cmd,
                    cwd=path.parent,
                    env=env,
                    input="Offline tool check",
                    capture_output=True,
                    text=True,
                    timeout=15,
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
                raise ValueError("could not verify tool-free Codex execution")

    def preflight(self):
        """Check the saved account, installed CLI and actual tool exposure without a live call."""
        self.ready = False
        binary = Path(self.command[0]).resolve()
        if binary.suffix == ".js":
            vendor = binary.parents[1] / "node_modules" / "@openai"
            choices = list(vendor.glob("codex-*/vendor/*/bin/codex"))
            if len(choices) != 1:
                raise ValueError("cannot identify installed native Codex binary")
            binary = choices[0]
        with tempfile.TemporaryDirectory() as tmp:

            def probe(*args):
                try:
                    result = subprocess.run(
                        [str(binary), *args],
                        cwd=tmp,
                        env=self.env(tmp),
                        check=True,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    return result.stdout
                except (OSError, subprocess.SubprocessError) as exc:
                    raise ValueError("Codex CLI preflight failed") from exc

            version = probe("--version").strip()
            help_text = probe("--no-daemon", "exec", "--help")
            required = (
                "--json",
                "--ephemeral",
                "--ignore-user-config",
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
            check_features(probe(*self.flags, "features", "list"))
            try:
                data = binary.read_bytes()
            except OSError as exc:
                raise ValueError("cannot inspect Codex JSONL fields") from exc
            if not all(field.encode() in data for field in EVENT_FIELDS):
                raise ValueError("unsupported Codex JSONL vocabulary")
            self.binary = binary
            self.auth = self.home / "auth.json"
            if not self.auth.is_file() or self.auth.is_symlink():
                raise ValueError("saved file-based ChatGPT authentication required")
            self.catalog = restricted_catalog(self.home, self.model)
            self.verify_tools()
            self.session(Path(tmp).resolve())
            self.identity = version
            self.ready = True
            return version

    def session(self, root):
        env = self.env(root)
        if self.standin:
            return self.command, env, root, None
        # Only the CLI reads the saved credential. Its private home is separate from the workspace.
        link = Path(env["CODEX_HOME"]) / "auth.json"
        link.symlink_to(self.auth)
        cmd = sandbox(self.binary, root, auth=self.auth)
        work = root / "work"
        status = subprocess.run(
            [*cmd, "--no-daemon", "-c", 'cli_auth_credentials_store="file"', "login", "status"],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if status.returncode:
            raise ValueError("saved Codex login is unavailable")
        check_login(status.stdout + status.stderr)
        catalog = root / "catalog.json"
        catalog.write_text(self.catalog)
        return cmd, env, work, catalog

    def call(self, request, cancel):
        if not self.ready:
            raise ValueError("preflight required")
        if cancel.is_set():
            return Reply(error="cancelled", refused=True)
        with tempfile.TemporaryDirectory() as tmp:
            cmd, env, work, catalog = self.session(Path(tmp).resolve())
            path = work / "schema.json"
            path.write_text(encode(schema(request.role)))
            args = [*cmd, *self.command_line(path, catalog)]
            start = time.monotonic()
            with subprocess.Popen(
                args,
                cwd=work,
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
                if not self.standin and reply.error in ("incomplete usage", "invalid token subsets"):
                    reply.violation = True
                if interrupted or proc.returncode:
                    reply.error = "interrupted" if interrupted else "process failed"
                if (
                    kill(proc)
                    or set(work.iterdir()) != {path}
                    or path.is_symlink()
                    or not path.is_file()
                    or path.read_text() != encode(schema(request.role))
                ):
                    reply.violation = True
                    reply.error = "unexpected process or schema change"
                return reply
