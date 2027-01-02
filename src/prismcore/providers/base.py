"""The request and reply contract shared by every provider, and the workspace helpers they use."""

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
    steps: int | None = None  # Commands and file edits one try may make. Set by the run. None: no limit.


@dataclass
class Reply:
    body: dict | None = None  # The parsed final message.
    turns: list = field(default_factory=list)  # Raw usage per turn, as reported.
    artifact: str | None = None  # The collected file, if it was readable.
    artifact_error: str = ""  # Why no artifact was collected.
    events: list = field(default_factory=list)  # Recorded tool use. Never an error.
    workspace: str = ""  # The private directory the call ran in.
    error: str = ""
    refused: bool = False
    diagnostic: str = ""
    duration: float = 1.0
    fault: str = ""  # Empty on success. Otherwise a class from HELD or ENDED.
    # Set by the run when it is ending for good, so nothing will continue this assignment.
    export: bool = False


# The assignment waits for a retry or a resume.
HELD = ("transient", "limit", "auth", "interrupted")
# The assignment is over. Trying the same request again would not help, or the run ended this call.
ENDED = ("request", "timeout", "steps", "output")
# The model worked in these calls, whatever the result was worth. They prove that the provider works.
ANSWERED = ("", "output", "steps")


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
    return reply


def prepare(request, work):
    """Write the request's files unless this workspace already holds them.

    The CLI home setup may create empty helper directories first. Those do not mean the call
    has started editing, so a retry or a resume keeps a partly edited file and a first call
    still receives the request.
    """
    work = Path(work)
    if work.is_dir() and any((work / name).exists() for name in request.files):
        return work
    return materialize(request, work)


def materialize(request, root):
    """Write the request's files into a fresh directory."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for name, content in request.files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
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
