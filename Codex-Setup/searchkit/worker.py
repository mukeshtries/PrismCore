"""Role protocols, private views and one-proposal worker policy."""

import json
from dataclasses import dataclass
from pathlib import Path

from .search import select

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = {name: (ROOT / "prompts" / f"{name}.md").read_text() for name in ("split", "receive", "worker")}


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def parse(text):
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("duplicate JSON key")
        return dict(pairs)

    def reject(_):
        raise ValueError("nonfinite JSON number")

    return json.loads(text, object_pairs_hook=unique, parse_constant=reject)


def fields(data, names):
    if type(data) is not dict or set(data) != set(names):
        raise ValueError("unexpected fields")


def line(value):
    if not isinstance(value, str) or not value.strip() or len(value.splitlines()) != 1 or len(value) > 512:
        raise ValueError("expected a concise nonempty line")
    return value.strip()


def directions(data, count):
    fields(data, ["directions"])
    rows = data["directions"]
    if type(rows) is not list or len(rows) != count:
        raise ValueError("wrong direction count")
    keys = set()
    for row in rows:
        fields(row, ["representation", "construction", "improvement"])
        key = tuple(line(row[k]).casefold() for k in sorted(row))
        if key in keys:
            raise ValueError("duplicate direction")
        keys.add(key)
    return rows


def validate_decisions(data, batch):
    fields(data, ["decisions"])
    rows = data["decisions"]
    if type(rows) is not list or len(rows) != len(batch):
        raise ValueError("wrong slot count")
    actions = {}
    combinations = 0
    for row in rows:
        fields(row, ["slot", "action", "reason", "note"])
        slot = line(row["slot"])
        if slot not in batch or slot in actions or row["action"] not in ("adopt", "ignore", "combine"):
            raise ValueError("invalid slot or action")
        line(row["reason"])
        if row["action"] == "combine":
            line(row["note"])
            combinations += 1
        elif row["note"] is not None:
            raise ValueError("unexpected integration note")
        actions[slot] = row
    if combinations > 1:
        raise ValueError("multiple combinations")
    return actions


def proposal(data, parent, text):
    fields(data, ["artifact", "edit", "summary", "change"])
    line(data["summary"])
    line(data["change"])
    artifact, edit = data["artifact"], data["edit"]
    if (artifact is None) == (edit is None):
        raise ValueError("provide one artifact or edit")
    if edit is not None:
        fields(edit, ["parent", "replacements"])
        changes = edit["replacements"]
        if edit["parent"] != parent or not isinstance(changes, list) or not 1 <= len(changes) <= 64:
            raise ValueError("wrong edit base or count")
        artifact = text
        for change in changes:
            fields(change, ["old", "new"])
            old, new = change["old"], change["new"]
            if (
                not isinstance(old, str)
                or not old
                or not isinstance(new, str)
                or artifact.count(old) != 1
                or artifact.find(old) != artifact.rfind(old)
            ):
                raise ValueError("edit must identify one exact match")
            artifact = artifact.replace(old, new, 1)
    if not isinstance(artifact, str) or not artifact.strip() or len(artifact.encode()) > 65536:
        raise ValueError("invalid artifact")
    return artifact


def schema(role):
    def obj(**props):
        return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}

    def array(items):
        return {"type": "array", "items": items}

    string = {"type": "string"}
    optional = {"type": ["string", "null"]}
    if role in ("root", "group"):
        return obj(directions=array(obj(representation=string, construction=string, improvement=string)))
    if role == "receiver":
        return obj(
            decisions=array(
                obj(
                    slot=string,
                    action={"type": "string", "enum": ["ignore", "adopt", "combine"]},
                    reason=string,
                    note=optional,
                )
            )
        )
    edit = obj(parent=string, replacements=array(obj(old=string, new=string)))
    return obj(artifact=optional, edit={"anyOf": [edit, {"type": "null"}]}, summary=string, change=string)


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
