"""Private views, prompt rendering and one-proposal worker policy."""

from dataclasses import dataclass
from importlib.resources import files

from ..orchestration.search import select
from ..serialization import encode
from .protocol import proposal

PROMPTS = files("prismcore") / "prompts"
TEMPLATES = {name: (PROMPTS / f"{name}.md").read_text() for name in ("split", "receive", "worker")}


@dataclass(frozen=True)
class Request:
    role: str
    actor: str
    round: int
    view: dict
    prompt: str


class Context:
    def __init__(self, cfg):
        self.cfg = cfg

    def recent(self, track):
        rows = track.history[-self.cfg.history :] if self.cfg.history else []
        return [dict(summary=c.summary, score=c.score, status=c.status, change=c.change) for c in rows]

    @staticmethod
    def describe(c, artifacts):
        key = next((k for k, v in artifacts.items() if v == c.artifact), None)
        if key is None:
            key = f"a{len(artifacts)}"
            artifacts[key] = c.artifact
        return dict(
            id=c.id,
            artifact=key,
            score=c.score,
            summary=c.summary,
            change=c.change,
            author=c.author,
            direction=c.direction,
            status=c.status,
        )

    def receiver(self, track, batch, metric, tree=None):
        artifacts = {}
        best = self.describe(track.best, artifacts)
        offers = [
            dict(
                slot=slot,
                source=slot,
                group=tree.group(slot, track.name) if tree else slot,
                seen=c.artifact in track.seen,
                **self.describe(c, artifacts),
            )
            for slot, c in batch.items()
        ]
        return dict(
            direction=track.direction,
            metric=metric,
            best=best,
            recent=self.recent(track),
            offers=offers,
            artifacts=artifacts,
        )

    def worker(self, public, track, parent, reference, note):
        artifacts = {}
        base = self.describe(parent, artifacts)
        base["feedback"] = parent.feedback
        ref = self.describe(reference, artifacts) if reference else None
        return dict(
            task=public,
            direction=track.direction,
            parent=base,
            recent=self.recent(track),
            reference=ref,
            note=note,
            artifacts=artifacts,
        )

    def render(self, role, view):
        if role in ("root", "group"):
            return TEMPLATES["split"].format(
                K=view["K"],
                public_task=view["task"],
                parent_direction_if_any=encode(view["direction"]) if "direction" in view else "",
            )
        if role == "receiver":
            return TEMPLATES["receive"].format(
                metric_and_fixed_direction=encode({k: view[k] for k in ("metric", "direction")}),
                local_best_and_progress=encode({k: view[k] for k in ("best", "recent")}),
                offers_and_artifacts=encode({k: view[k] for k in ("offers", "artifacts")}),
            )
        return TEMPLATES["worker"].format(
            public_task=view["task"],
            fixed_direction=encode(view["direction"]),
            parent_and_feedback=encode({"parent": view["parent"], "artifacts": view["artifacts"]}),
            recent_local_results=encode(view["recent"]),
            optional_reference_and_note=encode({"reference": view["reference"], "note": view["note"]})
            if view["reference"]
            else "",
        )

    def request(self, role, actor, number, view):
        return Request(role, actor, number, view, self.render(role, view))


class Worker:
    """Override context, generation or assignment policy independently."""

    def __init__(self, context):
        self.context = context

    def assignment(self, task, track):
        parent, ref, note = select(track)
        view = self.context.worker(task, track, parent, ref, note)
        return self.context.request("worker", track.name, track.round + 1, view), parent, ref

    def generate(self, provider, request, cancel):
        return provider.call(request, cancel)

    def apply(self, result, parent):
        return proposal(result, parent.id, parent.artifact)
