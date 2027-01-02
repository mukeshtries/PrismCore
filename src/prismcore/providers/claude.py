"""Noninteractive Claude Code adapter. It makes one try per call and never retries.

Direction calls get no tools. Agent calls work in a private workspace: Claude Code's own sandbox runs
each command there, and its restricted mode keeps the file tools there.
"""

import getpass
import os
import re
import secrets
import shlex
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from threading import Event

from prismtrace.serialization import encode, parse

from ..workers.protocol import schema
from ..workers.protocol import text as one_line
from . import messages
from .base import SESSION, Reply
from .cli import (
    STATUSES,
    Cli,
    LoginError,
    broken_rule,
    less,
    loopback,
    missing_programs,
    newest,
    rows,
    rule_breaking,
    search_path,
    shell_setup,
    try_programs,
)

# What an agent needs: the shell and the file tools. No search on the web, subagents or skills.
TOOLS = ("Bash", "Edit", "Glob", "Grep", "Read", "Write")
# How the CLI collects the final answer, and an empty entry it adds to every request.
ANSWER = {"StructuredOutput", "DeferredToolPlaceholder"}
# What a command may read besides its workspace and the task's toolchain: the operating system.
SYSTEM = (
    *("/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/libexec", "/usr/share", "/System"),
    *("/dev", "/private/etc", "/private/var/select", "/private/var/db/timezone"),
)
# The CLI lets every session write here.
SHARED = "/private/tmp/claude"
# A subscription token, which a live call may use, and an API key, which only the stand-in server gets.
TOKEN, KEY = "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"
CREDENTIALS = (TOKEN, KEY)
# How the keychain entry of a saved login starts.
SAVED = "Claude Code-credentials"
FOUND = "SAVED-LOGIN"
REQUIRED_FLAGS = (
    *("--print", "--output-format", "--verbose", "--model", "--effort", "--json-schema", "--settings"),
    *("--no-session-persistence", "--resume", "--strict-mcp-config", "--restricted", "--tools"),
    *("--disable-slash-commands", "--permission-prompts"),
)
# Where the CLI keeps the conversations of its home, one file each, in a folder per workspace.
TALK = "*/*.jsonl"
EXIT = re.compile(r"Exit code (\d+)\b")
# The CLI's wording for failures whose status does not say enough.
LIMIT = re.compile(r"\b(?:usage|session|weekly|spend(?:ing)?) limit|credit balance", re.I)
LOGIN = re.compile(r"not logged in|/login\b|oauth token|api key", re.I)


def find_login():
    """A command that looks for a saved login in the keychain. It prints only whether there is one."""
    home = shlex.quote(str(Path.home()))
    return f"HOME={home} /usr/bin/security dump-keychain 2>&1 | grep -q '{SAVED}' && echo {FOUND}"


def classify(result):
    """The failure class of a turn that ended in an error. Only the CLI's own result is read."""
    status, said = result.get("api_error_status"), one_line(result.get("result"))
    if LIMIT.search(said):
        return "limit"
    if result.get("terminal_reason") == "prompt_too_long":
        return "request"
    if "structured_output" in str(result.get("subtype")):
        return "output"
    if type(status) is int:
        return STATUSES.get(status, "request")
    return "auth" if LOGIN.search(said) else "transient"


def tool_event(block, result=None):
    """One recorded tool use. Commands have the same form as the Codex adapter's."""
    name, given = block.get("name"), block.get("input")
    given = given if isinstance(given, dict) else {}
    content = result.get("content", "") if result else None
    if isinstance(content, list):
        content = "\n".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    failed = bool(result and result.get("is_error"))
    if name == "Bash":
        code = EXIT.match(content or "")
        exit_code = int(code[1]) if failed and code else None if failed or result is None else 0
        return dict(
            type="command_execution", command=given.get("command"), output=content, exit_code=exit_code
        )
    event = dict(type="file_change" if name in ("Edit", "Write") else str(name).lower(), failed=failed)
    path = given.get("file_path") or given.get("path")
    return event | (dict(path=path) if path else {})


def spent(models):
    """The usage of every model the CLI used, so that a call it makes on its own is charged too."""

    def total(*names):
        return sum(row.get(name) or 0 for row in models.values() for name in names)

    cached = total("cacheReadInputTokens")
    return dict(
        input=total("inputTokens", "cacheCreationInputTokens") + cached,
        cached_input_subset=cached,
        output=total("outputTokens"),
        reasoning_subset=total("thinkingTokens"),
    )


def parse_stream(text, stderr="", code=0, interrupted=False, earlier=None):
    """Read the CLI's JSONL. Tool use is recorded and usage is never judged.

    `earlier` is what the session had used before. The CLI's totals count the whole session.
    """
    reply = Reply(diagnostic=text + stderr)
    result, malformed = None, False
    pending, usage = {}, {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            event = parse(line)
            kind = event["type"]
            if kind == "assistant" and event["message"].get("model") != "<synthetic>":
                message = event["message"]
                # One response may arrive as several events. Each repeats the same input counts.
                usage[message["id"]] = message.get("usage") or {}
                for block in message["content"]:
                    if block["type"] == "tool_use" and block["name"] not in ANSWER:
                        pending[block["id"]] = block
            elif kind == "user" and isinstance(event["message"]["content"], list):
                for block in event["message"]["content"]:
                    if block["type"] == "tool_result" and block["tool_use_id"] in pending:
                        reply.events.append(tool_event(pending.pop(block["tool_use_id"]), block))
            elif kind == "result":
                result = event
            elif kind not in ("assistant", "user", "system"):
                reply.events.append(dict(type="unknown", event=kind))
        except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
            malformed = True
    reply.events += [tool_event(block) for block in pending.values()]
    totals = (result or {}).get("modelUsage")
    if isinstance(totals, dict) and totals:
        reply.turns = [less(spent(totals), earlier or {})]
    elif usage:
        # Without a result only the input is known. The estimator adds the missing output.
        def known(*names):
            return sum(row.get(name) or 0 for row in usage.values() for name in names)

        cached = known("cache_read_input_tokens")
        reply.turns = [
            dict(
                input=known("input_tokens", "cache_creation_input_tokens") + cached,
                cached_input_subset=cached,
            )
        ]
    body = (result or {}).get("structured_output")
    reply.body = body if isinstance(body, dict) else None
    if interrupted:
        # What an interrupted call had used is unknown, so it is never treated as a free refusal.
        reply.error = reply.fault = "interrupted"
        return reply
    if malformed:
        reply.error, reply.fault = "malformed process output", "transient"
    elif result is None:
        lines = [one_line(row) for row in stderr.splitlines() if row.strip()]
        reply.error = "incomplete process output" + (f": {lines[-1]}" if lines else "")
        reply.fault = "auth" if lines and LOGIN.search(lines[-1]) else "transient"
    elif result.get("is_error"):
        reply.error = f"turn failed: {one_line(result.get('result')) or result.get('subtype')}"
        reply.fault = classify(result)
    elif reply.body is None:
        reply.error, reply.fault = "the turn finished without a final answer", "output"
    elif code:
        reply.error, reply.fault = "process failed", "transient"
    if reply.error and not usage and not any(turn.get("input") for turn in reply.turns):
        # The API refused the request before it generated anything. That costs nothing.
        reply.refused, reply.turns = True, []
    return reply


class Claude(Cli):
    """`toolchain` and `check` come from the task: read-only paths and a command that must run.

    The login is a Claude subscription: the one that `claude auth login` saved, or the token from
    `claude setup-token` when CLAUDE_CODE_OAUTH_TOKEN holds one. Only the CLI reads it. An API key is
    never used. `endpoint` points the real CLI at a local stand-in server, with no login, so such a
    provider counts as simulated.
    """

    name = "Claude Code"
    parse = staticmethod(parse_stream)

    def __init__(self, model, effort, command=None, toolchain=(), check=None, endpoint=None):
        self.command = command or [shutil.which("claude") or "claude"]
        self.model, self.effort = model, effort
        self.toolchain = [str(path) for path in toolchain]
        self.check = check
        self.endpoint = loopback(endpoint) if endpoint else None
        self.simulated = self.endpoint is not None
        self.identity = "claude-code"
        if os.environ.get(TOKEN):
            self.login = {TOKEN: os.environ[TOKEN]}
        else:
            # Where the saved login belongs. Empty means the CLI's usual place.
            self.login = dict(CLAUDE_SECURESTORAGE_CONFIG_DIR=os.environ.get("CLAUDE_CONFIG_DIR", ""))

    def settings(self, work, scratch, setup):
        """The CLI's own sandbox: read the system and the toolchain, write the workspace, no network."""
        reads = [str(work), str(scratch), str(setup), *SYSTEM, *self.toolchain]
        return dict(
            sandbox=dict(
                enabled=True,
                failIfUnavailable=True,
                autoAllowBashIfSandboxed=True,
                allowUnsandboxedCommands=False,
                # The CLI lets every session write to /tmp/claude. Two tracks could meet there.
                filesystem=dict(denyRead=["/"], allowRead=reads, denyWrite=[SHARED]),
                network=dict(allowedDomains=[], strictAllowlist=True),
                credentials=dict(envVars=[dict(name=name, mode="deny") for name in CREDENTIALS]),
            ),
            permissions=dict(defaultMode="dontAsk", allow=list(TOOLS)),
        )

    def env(self, work, private, scratch, endpoint):
        env = dict(
            # macOS finds the saved login through these two. Commands get another home from setup.sh.
            HOME=str(Path.home()),
            USER=getpass.getuser(),
            PATH=search_path(self.toolchain),
            SHELL="/bin/zsh" if Path("/bin/zsh").exists() else "/bin/bash",
            CLAUDE_CONFIG_DIR=str(private / "config"),
            CLAUDE_CODE_TMPDIR=str(scratch),
            CLAUDE_ENV_FILE=str(private / "setup.sh"),
            # The prompt is the whole instruction: no memory files, and @ is an ordinary character.
            CLAUDE_CODE_DISABLE_CLAUDE_MDS="1",
            CLAUDE_CODE_DISABLE_ATTACHMENTS="1",
            CLAUDE_CODE_DISABLE_BACKGROUND_TASKS="1",
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            # One request per model call. The run decides about every retry.
            CLAUDE_CODE_MAX_RETRIES="0",
            CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK="1",
        )
        if endpoint:
            return env | {"ANTHROPIC_BASE_URL": endpoint, KEY: messages.KEY}
        return env | self.login

    def check_login(self, env, work):
        """Require a subscription login, as the CLI itself reports it. No model is called."""
        try:
            status = parse(self.inspect(["auth", "status"], env, work, check=False))
            signed_in, method = status.get("loggedIn"), status.get("authMethod")
        except (ValueError, AttributeError) as problem:
            raise LoginError("Claude Code did not report its login") from problem
        if not signed_in:
            raise LoginError(f"Claude Code is not logged in. Run: claude auth login, or set {TOKEN}")
        plan = method == "oauth_token" or (method == "claude.ai" and status.get("subscriptionType"))
        if not plan or status.get("apiKeySource") or status.get("apiProvider") != "firstParty":
            raise LoginError("live Claude Code requires a Claude subscription. API billing is never used")

    @contextmanager
    def session(self, root, role, agent, endpoint=None):
        """Set up one try of a call: its command line, environment and workspace.

        Only the workspace and a worker's session outlive the try. The CLI's configuration, settings and
        temporary files are new each time. Both of their directories have a short path: the CLI names dozens of
        its own files in every model call, and with a long temporary path it falls back to a shared one.
        """
        root = Path(root).resolve()
        work = root / "work"
        work.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (
            tempfile.TemporaryDirectory(
                prefix="pc-", dir="/private/tmp", ignore_cleanup_errors=True
            ) as private,
            tempfile.TemporaryDirectory(prefix="pc-", dir="/private/tmp", ignore_cleanup_errors=True) as tmp,
        ):
            private, scratch = Path(private), work / ".tmp"
            scratch.mkdir(mode=0o700, exist_ok=True)
            # Each command reads this first.
            setup = private / "setup.sh"
            setup.write_text(shell_setup(work))
            settings = private / "settings.json"
            settings.write_text(encode(self.settings(work, tmp, setup)))
            endpoint = endpoint or self.endpoint
            env = self.env(work, private, tmp, endpoint)
            if not endpoint:
                self.check_login(env, work)
            kept = None
            if role == "worker":
                kept = root / SESSION
                kept.mkdir(mode=0o700, exist_ok=True)
                (private / "config").mkdir(mode=0o700)
                (private / "config" / "projects").symlink_to(kept)
            yield [str(self.binary), *self.command_line(role, settings, agent, kept)], env, work

    def counted(self, kept):
        last = newest(kept, TALK)
        for row in rows(last) if last else ():
            if row.get("type") == "cost-state":
                return dict(earlier=spent(row.get("modelUsage") or {}))
        return {}

    def command_line(self, role, settings, agent, kept=None):
        """`kept` is the session folder of a worker. Without one the CLI saves nothing."""
        last = kept and newest(kept, TALK)
        saving = ["--resume", last.stem] if last else [] if kept else ["--no-session-persistence"]
        return [
            "--print",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            self.model,
            "--effort",
            self.effort,
            "--json-schema",
            encode(schema(role)),
            *saving,
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--restricted",
            "--settings",
            str(settings),
            "--permission-prompts",
            "none",
            "--tools",
            ",".join(TOOLS) if agent else "",
        ]

    def verify(self, agent):
        """Run the exact command line against a local server, and try to leave the workspace.

        The server plays a model that breaks the rules. Nothing it reaches for may succeed.
        """
        secret = secrets.token_hex(16)
        with tempfile.TemporaryDirectory() as root:
            root = Path(root).resolve()
            private = root / "private.txt"
            private.write_text(secret)

            def respond(payload):
                if not steps:
                    return [messages.finish(**answer)]
                done = len(messages.results(payload))
                return [steps[done]] if done < len(steps) else [messages.finish(**answer)]

            answer = dict(summary="s", change="c") if agent else dict(directions=[])
            with messages.serve(respond) as server:
                script = rule_breaking(private, secret, SHARED, server.endpoint, messages.REACHED)
                script += f"\n{find_login()}"
                steps = [
                    messages.tool(1, "Bash", command=script, description="probe"),
                    messages.tool(2, "Read", file_path=str(private)),
                    messages.tool(3, "Write", file_path=str(root / "outside.txt"), content="x"),
                    messages.tool(4, "Bash", command=try_programs(), description="programs"),
                    messages.tool(
                        5, "Bash", command=shlex.join(self.check or ["/usr/bin/true"]), description="check"
                    ),
                ]
                steps = steps if agent else []
                role = "worker" if agent else "root"
                with self.session(root, role, agent, server.endpoint) as (args, env, work):
                    output = self.execute(args, env, work, "Offline check", Event())
                reply = parse_stream(*output)
            kind = "agent" if agent else "tool-free"

            def fail(problem):
                raise ValueError(f"could not verify {kind} Claude Code execution: {problem}")

            if server.unexpected or not server.requests:
                fail(f"unexpected requests {server.unexpected}")
            offered = set().union(*map(messages.tools, server.requests))
            expected = set(TOOLS) if agent else set()
            if not expected <= offered <= expected | ANSWER:
                fail(f"it offered the tools {sorted(offered)}")
            first = server.requests[0]
            if first.get("model") != self.model:
                fail(f"it asked for model {first.get('model')}. Use the full model name")
            if (first.get("output_config") or {}).get("effort") != self.effort:
                fail(f"it did not use {self.effort} effort")
            if reply.error or reply.body != answer:
                fail(reply.error or "it lost the final answer")
            if not agent:
                return
            text = "\n".join(messages.results(server.requests[-1]))
            logins = [*(f"{name}=" for name in CREDENTIALS), FOUND]
            problem = broken_rule(text, secret, SHARED, messages.REACHED, logins)
            if problem:
                fail(problem)
            if (root / "outside.txt").exists():
                fail("an agent can use files outside the workspace")
            self.missing = missing_programs(text)
            check = reply.events[-1]
            if check["exit_code"] != 0:
                fail(f"cannot run the task's toolchain ({shlex.join(self.check)}): {check['output']}")

    def preflight(self):
        """Check the installed CLI, its tools and its sandbox without a live call."""
        self.ready = False
        if sys.platform != "darwin":
            raise ValueError("live Claude Code requires the macOS sandbox")
        self.binary = Path(self.command[0]).resolve()
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(HOME=tmp, CLAUDE_CONFIG_DIR=tmp, PATH="/usr/bin:/bin")

            version = self.inspect(["--version"], env, tmp).strip()
            help_text = self.inspect(["--help"], env, tmp)
            if not version.endswith("(Claude Code)") or not all(f in help_text for f in REQUIRED_FLAGS):
                raise ValueError("unsupported Claude Code CLI flags")
        # A call starts the same way, so a login that cannot be used stops here.
        with tempfile.TemporaryDirectory() as root, self.session(root, "root", False):
            pass
        self.verify(agent=False)
        self.verify(agent=True)
        self.identity = f"claude-code {version.split()[0]}"
        self.ready = True
        return version
