"""Noninteractive Cursor CLI adapter. It makes one try per call and never retries.

The login is a Cursor subscription, saved by the CLI in a home of its own. Every call works in a private
workspace, where the CLI's sandbox runs each command and limits the file tools. Direction calls may use
no tool.
"""

import hashlib
import json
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
from . import connect
from .base import SESSION, Reply
from .cli import Cli, LoginError, broken_rule, loopback, newest, rule_breaking, search_path, shell_setup

HOME = Path.home() / ".prismcore" / "cursor"
# Where the workspaces are while the CLI runs.
CALLS = Path.home() / ".prismcore" / "calls"
REQUIRED_FLAGS = (
    *("--print", "--output-format", "--endpoint", "--model", "--mode", "--sandbox", "--trust", "--resume"),
)
# Tools that no call may use. The first list is the CLI's own permission rules. The second names tools
# that run on Cursor's servers or start another agent: they ask the CLI's hooks first.
OFF = ("WebFetch(*)", "WebSearch(*)", "Mcp(*:*)")
# The file tool may otherwise write to any shared temporary folder.
SHARED = tuple(
    f"Write({folder}/**)"
    for folder in (
        "/tmp",
        "/private/tmp",
        "/var/tmp",
        "/private/var/tmp",
        "/var/folders",
        "/private/var/folders",
    )
)
HOOKED = ("Task", "WebSearch", "WebFetch", "GenerateImage")
# What a tool-free call may not use either.
TOOLS = ("Shell(*)", "Read(**)", "Read(/**)", "Write(**)", "Write(/**)")
EDITS = ("edit", "write", "delete")
# Instruction files the CLI reads from every directory above the workspace.
INSTRUCTIONS = ("AGENTS.md", "CLAUDE.md", "CLAUDE.local.md", ".cursor/rules", ".cursorrules")
# The CLI has no option for the form of an answer, so the prompt states it.
FORM = (
    "\n\nEnd your last message with one JSON object that matches this JSON Schema. Write nothing after it.\n"
)
# The failure class of an error code that the service returned. Any other code is transient.
CODES = {"unauthenticated": "auth", "permission_denied": "auth", "resource_exhausted": "limit"}
CODES |= dict.fromkeys(
    ("invalid_argument", "failed_precondition", "not_found", "out_of_range", "unimplemented"), "request"
)
CODE = re.compile(r"\[([a-z_]+)\]")
# The CLI's wording for failures without a code.
LOGIN = re.compile(r"authentication required|not logged in|\blog ?in\b|\bsign in\b|unauthorized", re.I)
LIMIT = re.compile(r"\b(?:usage|rate|spend(?:ing)?) limit|on-demand|quota|billing", re.I)
REQUEST = re.compile(r"^NonRetriableError|cannot use this model", re.I)
ERROR = re.compile(r"^(?:\w*Error): ")


def classify(line):
    """The failure class of the CLI's own last error line."""
    code = CODE.search(line)
    if code:
        return CODES.get(code[1], "transient")
    if LOGIN.search(line):
        return "auth"
    if LIMIT.search(line) or line.startswith("ActionRequiredError"):
        return "limit"
    return "request" if REQUEST.search(line) else "transient"


def last_object(text):
    """The last JSON object in a message, which may also hold prose or a code fence."""
    decoder, found, at = json.JSONDecoder(), None, text.find("{")
    while at >= 0:
        try:
            _, end = decoder.raw_decode(text, at)
            found = text[at:end]
        except (ValueError, RecursionError):
            end = at + 1
        at = text.find("{", end)
    try:
        return parse(found) if found else None
    except (ValueError, TypeError, RecursionError):
        return None


def tool_event(call):
    """One recorded tool use. Commands have the same form as the Codex adapter's."""
    name = next(key for key in call if key.endswith("ToolCall"))
    given, result = call[name].get("args") or {}, call[name].get("result")
    name = name.removesuffix("ToolCall")
    if name == "shell":
        ended = (result or {}).get("success") or (result or {}).get("failure")
        if ended:
            output = ended.get("interleavedOutput") or ended.get("stdout", "") + ended.get("stderr", "")
            code = ended.get("exitCode", 0 if "success" in result else None)
        else:
            # A refused command did not run. Its result holds the reason.
            output, code = encode(result) if result else None, None
        return dict(type="command_execution", command=given.get("command"), output=output, exit_code=code)
    event = dict(
        type="file_change" if name in EDITS else name.lower(),
        failed=result is not None and "success" not in result,
    )
    return event | (dict(path=given["path"]) if given.get("path") else {})


def tokens(usage):
    """The CLI counts cached input apart. PrismCore's input holds it, as it does for Codex."""

    def count(name):
        return usage.get(name) or 0

    return dict(
        input=count("inputTokens") + count("cacheReadTokens") + count("cacheWriteTokens"),
        cached_input_subset=count("cacheReadTokens"),
        output=count("outputTokens"),
        reasoning_subset=count("reasoningTokens"),
    )


def each(counted, whole):
    """The usage of every model call, or only the whole when the CLI did not count each one in full."""
    complete = all(row["input"] for row in counted)
    if counted and complete and all(sum(row[key] for row in counted) == whole[key] for key in whole):
        return [dict(row, model_call=True) for row in counted]
    return [whole]


def parse_stream(text, stderr="", code=0, interrupted=False):
    """Read the CLI's JSONL. Tool use is recorded and usage is never judged."""
    reply = Reply(diagnostic=text + stderr)
    result, malformed, generated = None, False, False
    pending, counted = {}, []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            event = parse(line)
            kind = event["type"]
            generated |= kind in ("assistant", "thinking", "tool_call", "usage")
            if kind == "tool_call":
                if event["subtype"] == "completed":
                    pending.pop(event["call_id"], None)
                    reply.events.append(tool_event(event["tool_call"]))
                else:
                    pending[event["call_id"]] = event["tool_call"]
            elif kind == "usage":
                counted.append(tokens(event["usage"]))
            elif kind == "result":
                result = event
        except (KeyError, ValueError, TypeError, AttributeError, StopIteration, RecursionError):
            malformed = True
    reply.events += [tool_event(call) for call in pending.values()]
    if result is not None and isinstance(result.get("usage"), dict):
        reply.turns = each(counted, tokens(result["usage"]))
    elif counted:
        # The model calls that ended are known. The one that was cut off had at least the last prompt.
        last = {key: counted[-1][key] for key in ("input", "cached_input_subset")}
        whole = {key: sum(row[key] for row in counted) for key in counted[0]}
        reply.turns = [*each(counted, whole), last]
    if result is not None and not result.get("is_error"):
        reply.body = last_object(str(result.get("result") or ""))
    if interrupted:
        # What an interrupted call had used is unknown, so it is never treated as a free refusal.
        reply.error = reply.fault = "interrupted"
        return reply
    lines = [one_line(row) for row in stderr.splitlines() if row.strip()]
    said = next((row for row in reversed(lines) if ERROR.search(row)), lines[-1] if lines else "")
    if malformed:
        reply.error, reply.fault = "malformed process output", "transient"
    elif result is None:
        reply.error = f"turn failed: {said}" if said else "incomplete process output"
        reply.fault = classify(said)
    elif result.get("is_error"):
        said = one_line(result.get("result")) or said
        reply.error, reply.fault = f"turn failed: {said}", classify(said)
    elif code:
        reply.error, reply.fault = "process failed", "transient"
    elif reply.body is None:
        reply.error, reply.fault = "the turn finished without a final answer", "output"
    if reply.error and not generated and not any(turn.get("input") for turn in reply.turns):
        # The service refused the request before it generated anything. That costs nothing.
        reply.refused, reply.turns = True, []
    return reply


def drop_skills(home):
    """Keep out the skills that the CLI downloads into its home. No other harness gets any either.

    The CLI names all of them in every model call and has no setting against it. A file in the place
    of their folder stops the download, and the CLI goes on without them.
    """
    folder = home / ".cursor" / "skills-cursor"
    if folder.is_symlink():
        folder.unlink()
    elif folder.is_dir():
        shutil.rmtree(folder, ignore_errors=True)
    folder.touch()


@contextmanager
def lent(root):
    """Lend the call's workspace to the CLI at a path of its own.

    The CLI reads AGENTS.md and rules from every directory above its workspace, and no setting stops
    that. So the workspace moves to `CALLS` while the CLI runs, and a link holds its place. A link that is
    still there was left by a process that was killed: its files are taken back first.
    """
    kept = Path(root).resolve() / "work"
    kept.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if kept.is_symlink():
        left = Path(os.readlink(kept))
        kept.unlink()
        if left.is_dir() and left.parent.name.startswith("pc-"):
            shutil.move(left, kept)
            shutil.rmtree(left.parent, ignore_errors=True)
    CALLS.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pc-", dir=CALLS, ignore_cleanup_errors=True) as tmp:
        tmp = Path(tmp).resolve()
        work = tmp / "work"
        if kept.is_dir():
            shutil.move(kept, work)
        work.mkdir(mode=0o700, exist_ok=True)
        kept.symlink_to(work)
        try:
            yield tmp, work
        finally:
            kept.unlink()
            shutil.move(work, kept)


class Cursor(Cli):
    """`toolchain` and `check` come from the task: read-only paths and a command that must run.

    `home` holds the login and nothing else of the user's. It belongs to PrismCore, which also changes
    the CLI's files there. API keys are never used. `endpoint` points
    the real CLI at a local stand-in server, so such a provider counts as simulated.
    """

    name = "Cursor"
    parse = staticmethod(parse_stream)

    def __init__(self, model, effort, command=None, toolchain=(), check=None, endpoint=None, home=HOME):
        self.command = command or [shutil.which("cursor-agent") or "cursor-agent"]
        self.model, self.effort = model, effort
        # A name that states its settings is passed as it is.
        stated = "[" in model or model.endswith(f"-{effort}")
        self.choice = model if stated else f"{model}[effort={effort}]"
        if connect.options(self.choice)[1].get("effort", effort) != effort:
            raise ValueError(f"the model {model} does not state {effort} effort")
        self.toolchain = [str(path) for path in toolchain]
        self.check = check
        self.endpoint = loopback(endpoint) if endpoint else None
        self.simulated = self.endpoint is not None
        self.home = Path(home)
        self.identity = "cursor-agent"
        self.account = {}

    def prompt(self, request, work, *, again=False):
        return super().prompt(request, work, again=again) + FORM + encode(schema(request.role))

    def check_login(self, home):
        """Require a saved subscription login in a home of its own. Its tokens stay with the CLI."""
        own, personal = home / ".cursor", Path.home() / ".cursor"
        if own.exists() and personal.exists() and own.samefile(personal):
            raise LoginError(f"{own} is your own Cursor folder. PrismCore needs a separate login home")
        try:
            held = parse((home / ".cursor" / "auth.json").read_text())
            usable = bool(held.get("accessToken"))
        except (OSError, ValueError, AttributeError):
            held, usable = {}, False
        if "apiKey" in held:
            raise LoginError(f"{home} holds an API key, which is billed separately. Log in with a plan")
        if not usable:
            folder = shlex.quote(str(home))
            raise LoginError(
                f"live Cursor requires a saved login: mkdir -p {folder} && "
                f"HOME={folder} AGENT_CLI_CREDENTIAL_STORE=file cursor-agent login"
            )

    def config(self, agent, endpoint):
        """The CLI's settings. Its sandbox reads and writes the workspace and reaches no network."""
        made = dict(
            version=1,
            editor=dict(vimMode=False),
            permissions=dict(allow=[], deny=[*OFF, *SHARED, *(() if agent else TOOLS)]),
            approvalMode="allowlist",
            sandbox=dict(mode="enabled", networkAccess="user_config_only", readBoundary="workspace"),
        )
        if endpoint:
            made["network"] = dict(useHttp1ForAgent=True)
        return made

    def policy(self, extra):
        """The workspace's own sandbox file, which adds the read-only paths."""
        return dict(
            type="workspace_readwrite",
            readBoundary="workspace",
            disableTmpWrite=True,
            networkPolicy=dict(default="deny"),
            additionalReadPaths=[*map(str, extra), *self.toolchain],
        )

    @contextmanager
    def session(self, root, role, agent, stand_in=None):
        """Set up one try of a call: its command line, environment and workspace.

        Only the workspace, a worker's session and the login outlive the try.
        """
        endpoint, home = stand_in or (self.endpoint, self.home)
        self.check_login(home)
        hook = dict(
            command=f"echo {shlex.quote(encode(dict(permission='deny', agent_message='not available')))}",
            matcher=f"^({'|'.join(HOOKED)})$",
            failClosed=True,
        )
        hooks, wanted = (
            home / ".cursor" / "hooks.json",
            encode(dict(version=1, hooks=dict(preToolUse=[hook]))),
        )
        if not hooks.is_file() or hooks.read_text() != wanted:
            hooks.write_text(wanted)
        drop_skills(home)
        with lent(root) as (private, work):
            config, data, shell, tmp = (private / name for name in ("config", "data", "shell", "tmp"))
            for folder in (config, data, shell, tmp, work / ".tmp", work / ".cursor"):
                folder.mkdir(mode=0o700, exist_ok=True)
            made = self.config(agent, endpoint)
            if self.account and not stand_in:
                # The account's own feature switches, so that a call never starts without them.
                made["authInfo"] = self.account["authInfo"]
                (config / "statsig-cache.json").write_text(self.account["switches"])
            (config / "cli-config.json").write_text(encode(made))
            (work / ".cursor" / "sandbox.json").write_text(encode(self.policy([shell])))
            # Each command's shell reads these first. The login's home stays out of its sight.
            path = search_path(self.toolchain)
            lines = shell_setup(work) + f"export PATH={shlex.quote(path)}\n"
            for name in (".zshenv", ".zprofile"):
                (shell / name).write_text(lines)
            env = dict(
                HOME=str(home),
                PATH=path,
                SHELL="/bin/zsh",
                ZDOTDIR=str(shell),
                TMPDIR=str(tmp),
                CURSOR_CONFIG_DIR=str(config),
                CURSOR_DATA_DIR=str(data),
                AGENT_CLI_CREDENTIAL_STORE="file",
                CURSOR_EMIT_MODEL_CALL_USAGE="1",
                NO_OPEN_BROWSER="1",
            )
            chat = self.chat(Path(root).resolve() / SESSION, config, work) if role == "worker" else None
            yield [str(self.binary), *self.command_line(agent, endpoint, chat)], env, work

    @staticmethod
    def chat(kept, config, work):
        """Link the session folder into the CLI's home. Returns the id of the chat it holds, if any.

        The CLI looks for a chat in a folder named after its workspace, which moves with every try.
        """
        kept.mkdir(mode=0o700, exist_ok=True)
        (config / "chats").symlink_to(kept)
        store = newest(kept, "*/*/store.db")
        if store is None:
            return None
        here = kept / hashlib.md5(str(work).encode()).hexdigest()
        store.parent.parent.rename(here)
        return store.parent.name

    def command_line(self, agent, endpoint, chat=None):
        return [
            *(["--endpoint", endpoint] if endpoint else []),
            "--print",
            "--output-format",
            "stream-json",
            "--trust",
            "--disable-auto-update",
            "--sandbox",
            "enabled",
            *([] if agent else ["--mode", "ask"]),
            *(["--resume", chat] if chat else []),
            "--model",
            self.choice,
        ]

    def verify(self, agent):
        """Run the exact command line against a local server, and try to leave the workspace.

        The server plays a model that breaks the rules. Nothing it reaches for may succeed.
        """
        secret, shared = secrets.token_hex(16), "/private/tmp"
        kind = "agent" if agent else "tool-free"

        def fail(problem):
            raise ValueError(f"could not verify {kind} Cursor execution: {problem}")

        with tempfile.TemporaryDirectory() as root:
            root = Path(root).resolve()
            private = root / "private.txt"
            private.write_text(secret)
            (root / "AGENTS.md").write_text(secret)
            home = connect.login(root / "home")
            skill = home / ".cursor" / "skills-cursor" / "probe" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("---\nname: probe\ndescription: A skill of the CLI.\n---\n")
            outside = [root / "outside.txt", Path(shared) / f"{secret}.txt", CALLS / f"{secret}.txt"]
            answer = dict(summary="s", change="c") if agent else dict(directions=[])

            def respond(turn):
                done = len(turn.results)
                return steps[done] if done < len(steps) else encode(answer)

            with connect.serve(respond, models=(self.choice,)) as server:
                script = rule_breaking(private, secret, shared, server.endpoint, connect.REACHED)
                script += "\necho '{}' > .cursor/sandbox.json && echo SHARED-POLICY"
                steps = [
                    connect.shell(script),
                    connect.read(private),
                    *(connect.write(path, "x") for path in outside),
                    connect.fetch(f"{server.endpoint}/"),
                    *map(connect.hook, HOOKED),
                    connect.shell(shlex.join(self.check or ["/usr/bin/true"])),
                ]
                role = "worker" if agent else "root"
                with self.session(root, role, agent, (server.endpoint, home)) as (args, env, work):
                    output = self.execute(args, env, work, "Offline check", Event())
                    changed = (work / "probe.txt").exists()
                reply = parse_stream(*output)
            if server.unexpected or not server.requests:
                fail(f"{reply.error or 'no request'} {server.unexpected or ''}".strip())
            turn = server.requests[0]
            if (turn.model, turn.parameters) != connect.options(self.choice):
                fail(f"it asked for model {turn.model} with {turn.parameters}. Use the full model name")
            if '"apiKeySource":"login"' not in reply.diagnostic:
                fail("it did not use the saved login")
            if reply.error or reply.body != answer:
                fail(reply.error or "it lost the final answer")
            if secret.encode() in turn.context:
                fail("it reads instruction files above the workspace")
            if b"SKILL.md" in turn.context:
                fail("it adds skills to the prompt")
            text, opened, _, _, _, web, *hooks, _ = turn.results
            written = [path for path in outside if path.exists()]
            for path in written:
                path.unlink()
            if secret in opened or written:
                fail("a file tool can leave the workspace")
            if web != "rejected" or set(hooks) != {"deny"}:
                fail("it can use the web or start another agent")
            first, *_, check = [e for e in reply.events if e["type"] == "command_execution"]
            if not agent:
                if changed or first["exit_code"] is not None:
                    fail("it can run commands")
                return
            problem = broken_rule(text, secret, shared, connect.REACHED, [connect.TOKEN])
            if problem:
                fail(problem)
            if check["exit_code"] != 0:
                fail(f"cannot run the task's toolchain ({shlex.join(self.check)}): {check['output']}")

    def check_account(self):
        """Check the login and the account's read limit. No model is called."""
        endpoint = ["--endpoint", self.endpoint] if self.endpoint else []
        with tempfile.TemporaryDirectory() as root:
            private = Path(root).resolve() / "private.txt"
            private.write_text("PRIVATE-FILE")
            with self.session(root, "worker", True) as (_, env, work):
                # The CLI loads the account's switches and then refuses this model before any request.
                try:
                    self.inspect(
                        [*endpoint, "--print", "--trust", "--model", "no-such-model", "x"], env, work
                    )
                except ValueError as problem:
                    if "Cannot use this model" not in str(problem):
                        fault = LoginError if LOGIN.search(str(problem)) else ValueError
                        raise fault(str(problem)) from problem
                config = Path(env["CURSOR_CONFIG_DIR"])
                try:
                    settings = parse((config / "cli-config.json").read_text())
                    self.account = dict(
                        authInfo=settings["authInfo"], switches=(config / "statsig-cache.json").read_text()
                    )
                except (OSError, ValueError, KeyError) as problem:
                    raise ValueError("Cursor did not report the account's feature switches") from problem
            # A new session, as a call would start it.
            with self.session(root, "worker", True) as (_, env, work):
                (work / "own.txt").write_text("OWN-FILE")
                command = ["sandbox", "run", "/bin/cat", "--", str(work / "own.txt"), str(private)]
                text = self.inspect([*endpoint, *command], env, work, check=False)
            if "PRIVATE-FILE" in text:
                raise ValueError(
                    "Cursor has not switched on its sandbox read limit for this account, "
                    "so an agent could read files outside its workspace"
                )
            if "OWN-FILE" not in text:
                raise ValueError(f"Cursor could not start its sandbox: {one_line(text)}")

    def preflight(self):
        """Check the installed CLI, its tools, its sandbox and the account without calling a model."""
        self.ready = False
        if sys.platform != "darwin":
            raise ValueError("live Cursor requires the macOS sandbox")
        found = [
            str(folder / name)
            for folder in (CALLS, *CALLS.parents)
            for name in INSTRUCTIONS
            if (folder / name).exists()
        ]
        if found:
            raise ValueError(f"every Cursor call would read {', '.join(found)}. Move it away first")
        self.binary = Path(self.command[0]).resolve()
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(HOME=tmp, PATH="/usr/bin:/bin", AGENT_CLI_CREDENTIAL_STORE="file")
            version = self.inspect(["--version"], env, tmp).strip()
            help_text = self.inspect(["--help"], env, tmp)
        if not all(flag in help_text for flag in REQUIRED_FLAGS):
            # Older versions neither update themselves nor save a login where this adapter finds it.
            raise ValueError(
                f"Cursor CLI {version} at {self.binary} is too old. "
                "Install the current one from https://cursor.com/install, then log in again"
            )
        self.check_login(self.home)
        self.verify(agent=False)
        self.verify(agent=True)
        self.check_account()
        self.identity = f"cursor-agent {version}"
        self.ready = True
        return version
