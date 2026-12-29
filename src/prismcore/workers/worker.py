"""Private workspaces, prompt rendering and one-proposal worker policy.

Every request is a pure function of the task and the track's recorded state, so replay rebuilds
the same prompt and files and compares them with what was stored.
"""

from importlib.resources import files

from ..orchestration.search import select
from ..providers.base import Request
from ..serialization import encode
from .protocol import DIRECTION

PROMPTS = files("prismcore") / "prompts"
TEMPLATES = {
    name: (PROMPTS / f"{name}.md").read_text() for name in ("split", "receive", "worker", "isolation")
}
FEEDBACK = "context/feedback.json"
ATTEMPTS = "context/attempts.jsonl"


def describe(direction):
    if not direction:
        return "None. The task statement is your only instruction."
    return "\n".join(f"- {name.capitalize()}: {direction[name]}" for name in DIRECTION)


def metadata(c, **extra):
    return encode(
        dict(
            id=c.id,
            score=c.score,
            status=c.status,
            summary=c.summary,
            change=c.change,
            direction=c.direction,
            author=c.author,
            **extra,
        )
    )


class Context:
    def __init__(self, task):
        self.task = task

    @staticmethod
    def attempts(track):
        """Every attempt of the track, oldest first, one JSON object per line."""
        rows = [
            dict(id=c.id, author=c.author, score=c.score, status=c.status, summary=c.summary, change=c.change)
            for c in track.history
        ]
        return "".join(encode(row) + "\n" for row in rows)

    def split(self, role, actor, count, direction=None):
        parent = f"\n# Parent direction\n\n{describe(direction)}\n" if direction else ""
        prompt = TEMPLATES["split"].format(K=count, public_task=self.task.public, parent_direction=parent)
        return Request(role, actor, 0, prompt)

    def receiver(self, track, batch, metric):
        name = self.task.artifact
        contents = {
            f"best/{name}": track.best.artifact,
            "best/record.json": metadata(track.best),
            ATTEMPTS: self.attempts(track),
        }
        for slot, offer in batch.items():
            contents[f"offers/{slot}/{name}"] = offer.artifact
            contents[f"offers/{slot}/record.json"] = metadata(
                offer, slot=slot, seen=offer.artifact in track.seen
            )
        prompt = TEMPLATES["receive"].format(
            artifact=name,
            slots=", ".join(batch),
            metric="lower scores are better" if metric == "min" else "higher scores are better",
            public_task=self.task.public,
            direction=describe(track.direction),
        )
        return Request(
            "receiver", track.name, track.round + 1, prompt + TEMPLATES["isolation"], contents, None, True
        )

    def worker(self, track, parent, reference, note):
        name = self.task.artifact
        contents = dict(self.task.support)
        contents[name] = parent.artifact
        contents[FEEDBACK] = encode(
            dict(id=parent.id, score=parent.score, status=parent.status, feedback=parent.feedback)
        )
        contents[ATTEMPTS] = self.attempts(track)
        workspace = "".join(f"- `{path}`: a public file of the task.\n" for path in sorted(self.task.support))
        combination = ""
        if reference:
            contents[f"reference/{name}"] = reference.artifact
            contents["reference/record.json"] = metadata(reference)
            contents["reference/note.md"] = note
            workspace += (
                f"- `reference/{name}`, `reference/record.json` and `reference/note.md`: "
                "a candidate from another track, its record, and what to integrate from it. Read only.\n"
            )
            combination = (
                f"\n# Combination\n\nThis round, integrate from the reference candidate:\n\n{note}\n"
            )
        prompt = TEMPLATES["worker"].format(
            artifact=name,
            workspace=workspace,
            public_task=self.task.public,
            direction=describe(track.direction),
            combination=combination,
        )
        return Request(
            "worker", track.name, track.round + 1, prompt + TEMPLATES["isolation"], contents, name, True
        )


class Worker:
    """Override context, generation or assignment policy independently."""

    def __init__(self, context):
        self.context = context

    def assignment(self, track):
        parent, ref, note = select(track)
        return self.context.worker(track, parent, ref, note), parent, ref, note

    def generate(self, provider, request, cancel, root=None):
        return provider.call(request, cancel, root)
