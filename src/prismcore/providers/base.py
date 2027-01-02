"""The request and reply contract shared by every provider, and the workspace helpers they use."""

import base64
import shutil
import zlib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Request:
    """One model call. The state machine builds it from the log. A provider only carries it out."""

    role: str
    actor: str
    round: int
    prompt: str
    files: dict = field(default_factory=dict)  # Relative path -> content of the private workspace.
    artifact: str | None = None  # The file to read back after the call.
    agent: bool = False  # An agent works in the workspace with tools. Otherwise one tool-free call.
    kind: str | None = None  # Of a worker round: explore or optimize.
    # The saved session that the agent goes on with. The state names it, and the run passes its files.
    session: str | dict | None = None
    step: int = 1  # Step number within a worker round (1-based).


@dataclass
class Reply:
    body: dict | None = None  # The parsed final message.
    turns: list = field(default_factory=list)  # Raw usage per turn, as reported.
    artifact: str | None = None  # The collected file, if it was readable.
    artifact_error: str = ""  # Why no artifact was collected.
    events: list = field(default_factory=list)  # Recorded tool use. Never an error.
    workspace: str = ""  # The private directory the call ran in.
    session: str | dict | None = None  # The files of a worker's session. The log holds only their name.
    error: str = ""
    refused: bool = False
    diagnostic: str = ""
    duration: float = 1.0
    fault: str = ""  # Empty on success. Otherwise a class from HELD or ENDED.


# The assignment waits for a retry or a resume.
HELD = ("transient", "limit", "auth", "interrupted")
# The assignment is over. Trying the same request again would not help.
ENDED = ("request", "output")
# The model worked in these calls, whatever the result was worth. They prove that the provider works.
ANSWERED = ("", "output")
# Where a worker's session is, beside its workspace. An agent cannot reach it there.
SESSION = "session"


def fault_of(reply):
    """The failure class of a reply. Providers set it; older replies are inferred from the error."""
    if reply.fault:
        return reply.fault
    if reply.refused or reply.error in ("interrupted", "cancelled"):
        return "interrupted"
    if reply.error:
        return "output"
    return ""


def unstarted(request, root, **fields):
    """The reply for a try that never ran. An earlier try may have left an edited artifact."""
    reply = Reply(**fields)
    if request.artifact and root is not None:
        reply.artifact, reply.artifact_error = collect(request, Path(root) / "work")
        reply.session = saved(Path(root) / SESSION)
    return reply


def saved(folder):
    """The files of a session as text, or None when there are none."""
    files = sorted(path for path in folder.rglob("*") if path.is_file() and path.suffix != ".db-shm")
    return {
        str(path.relative_to(folder)): base64.b64encode(zlib.compress(path.read_bytes())).decode()
        for path in files
    } or None


def reopen(request, folder):
    """Make the session of this try ready. Returns whether an earlier try of the same call began one.

    The agent goes on with a copy, so the saved session stays as it is. What an earlier try of the call
    added to its copy is kept.
    """
    if folder.is_dir():
        return True
    # A rename is the last step, so a stopped run never leaves half a session.
    partial = folder.with_name(f"{folder.name}.tmp")
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(mode=0o700, parents=True)
    for name, data in (request.session or {}).items():
        path = partial / name
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(zlib.decompress(base64.b64decode(data)))
    partial.rename(folder)
    return False


def step_again(root, step, *, mark=True):
    """Whether this call is a retry or resume of the same step inside `root`."""
    marker = Path(root) / "step"
    text = str(step)
    if marker.is_file() and marker.read_text() == text:
        return True
    if mark:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(text)
    return False


def prepare(request, work, *, overwrite=False):
    """Write the request's files into the workspace.

    When `overwrite` is False (step 1 or a retry of a step), an existing workspace is kept as it is so a
    retry or resume preserves partial edits. When `overwrite` is True (starting a new step in an existing
    workspace), the request's files are written in place, replacing symlinks or directories if needed.
    """
    work = Path(work)
    if not overwrite and work.is_dir() and any((work / name).exists() for name in request.files):
        return work
    return materialize(request, work)


def materialize(request, root):
    """Write the request's files into a directory."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for name, content in request.files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()
        path.write_bytes(content.encode())
    return root


def collect(request, root):
    """Read the artifact the call left behind. Returns the text, or None and the exact reason."""
    return read_back(request.artifact, root)


def read_back(name, root):
    """Read one file of a workspace that an agent may have changed. Nothing outside it is ever read."""
    root = Path(root).resolve()
    path = root / name
    if not path.exists() and not path.is_symlink():
        return None, f"{name} was missing when the call ended"
    # A link could point the trusted reader at a file outside the workspace.
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
        return None, f"{name} was not a regular file inside the workspace when the call ended"
    try:
        return path.read_bytes().decode(), ""
    except UnicodeDecodeError:
        return None, f"{name} was not UTF-8 text when the call ended"
    except OSError as error:
        return None, f"{name} could not be read when the call ended: {error.strerror}"
