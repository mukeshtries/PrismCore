"""Private workspaces, prompt rendering and one-proposal worker policy.

Every request is a pure function of the task and the track's recorded state, so replay rebuilds
the same prompt and files and compares them with what was stored.
"""

import re
from importlib.resources import files

from prismtrace.serialization import encode

from ..orchestration.search import OFFER, OURS, select
from ..providers.base import Request
from .protocol import DIRECTION

PROMPTS = files("prismcore") / "prompts"
TEMPLATES = {
    name: (PROMPTS / f"{name}.md").read_text() for name in ("split", "receive", "worker", "isolation")
}
FEEDBACK = "context/feedback.json"
ATTEMPTS = "context/attempts.jsonl"
TEMPLATE = dict(root="split", group="split", receiver="receive", worker="worker")
# The candidate fields each role may read. A new field stays hidden until it is listed here.
FIELDS = dict(
    worker=("id", "score", "status", "summary", "change", "owner"),
    receiver=("id", "score", "status", "summary", "change", "author", "direction", "slot", "seen"),
)
OWNERS = {OURS: "your track's best candidate", OFFER: "the candidate offered to your track"}


def describe(direction):
    if not direction:
        return "None. The task statement is your only instruction."
    return "\n".join(f"- {name.capitalize()}: {direction[name]}" for name in DIRECTION)


def record(role, candidate, **extra):
    """A candidate as the role may see it. A field that FIELDS does not list never reaches an agent."""
    known = vars(candidate) | extra
    return encode({name: known[name] for name in FIELDS[role] if name in known})


def inline(name, text):
    """A file as prompt text, in a fence longer than any run of backticks inside it."""
    fence = "`" * max(3, 1 + max(map(len, re.findall("`+", text)), default=0))
    return f"\n\n`{name}`:\n\n{fence}\n{text}\n{fence}"


class Context:
    """What each role sees. Every request is built by `request`, so no role can miss part of the task."""

    def __init__(self, task):
        self.task = task

    def request(self, role, actor, number, files=None, artifact=None, workspace="", **fields):
        """Agents find the task's files in their workspace. Tool-free roles get the statement's inlined."""
        task, agent = self.task, files is not None
        public = task.public
        if agent:
            files = {**task.support, **files}
            workspace = (
                "".join(f"- `{path}`: a public file of the task.\n" for path in sorted(task.support))
                + workspace
            )
        else:
            public += "".join(inline(name, task.support[name]) for name in task.statement or ())
        prompt = TEMPLATES[TEMPLATE[role]].format(
            artifact=task.artifact, public_task=public, workspace=workspace, **fields
        )
        if agent:
            prompt += TEMPLATES["isolation"]
        return Request(role, actor, number, prompt, files or {}, artifact, agent)

    @staticmethod
    def attempts(role, track):
        """Every attempt of the track, oldest first, one JSON object per line."""
        return "".join(record(role, c) + "\n" for c in track.history)

    def split(self, role, actor, count, direction=None):
        parent = f"\n# Parent direction\n\n{describe(direction)}\n" if direction else ""
        return self.request(role, actor, 0, K=count, parent_direction=parent)

    def receiver(self, track, batch, metric):
        role, name = "receiver", self.task.artifact
        contents = {
            f"best/{name}": track.best.artifact,
            "best/record.json": record(role, track.best),
            ATTEMPTS: self.attempts(role, track),
        }
        for slot, offer in batch.items():
            contents[f"offers/{slot}/{name}"] = offer.artifact
            contents[f"offers/{slot}/record.json"] = record(
                role, offer, slot=slot, seen=offer.artifact in track.seen
            )
        return self.request(
            role,
            track.name,
            track.round + 1,
            contents,
            slots=", ".join(batch),
            metric="lower scores are better" if metric == "min" else "higher scores are better",
            direction=describe(track.direction),
        )

    def worker(self, track, parent, reference=None, note=None, owners=None):
        role, name = "worker", self.task.artifact
        contents = {
            name: parent.artifact,
            FEEDBACK: encode(
                dict(id=parent.id, score=parent.score, status=parent.status, feedback=parent.feedback)
            ),
            ATTEMPTS: self.attempts(role, track),
        }
        workspace = combination = ""
        if reference:
            start, other = owners
            contents[f"reference/{name}"] = reference.artifact
            contents["reference/record.json"] = record(role, reference, owner=other)
            contents["reference/note.md"] = note
            workspace = (
                f"- `reference/{name}`, `reference/record.json` and `reference/note.md`: the other "
                "candidate of this round's combination, its record, and what to integrate. Read only.\n"
            )
            combination = (
                "\n# Combination\n\nThis round combines two candidates:\n\n"
                f"- `{name}` is {start}, {OWNERS[start]}. Edit this file.\n"
                f"- `reference/{name}` is {other}, {OWNERS[other]}. Only read it.\n\n"
                f"Your track's orchestrator wrote what to integrate, using the same names:\n\n{note}\n"
            )
        return self.request(
            role,
            track.name,
            track.round + 1,
            contents,
            name,
            workspace,
            direction=describe(track.direction),
            combination=combination,
        )


class Worker:
    """Override context, generation or assignment policy independently."""

    def __init__(self, context):
        self.context = context

    def assignment(self, track):
        parent, ref, note, owners = select(track)
        return self.context.worker(track, parent, ref, note, owners), parent, ref, note

    def generate(self, provider, request, cancel, root=None):
        return provider.call(request, cancel, root)
