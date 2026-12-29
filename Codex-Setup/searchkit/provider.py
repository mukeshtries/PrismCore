"""Providers receive a single private request, never a run or evaluator handle."""

import random
from dataclasses import dataclass, field
from statistics import median

from .storage import digest
from .worker import encode, parse


@dataclass
class Reply:
    body: dict | None = None
    turns: list = field(default_factory=list)
    error: str = ""
    refused: bool = False
    violation: bool = False
    diagnostic: str = ""
    duration: float = 1.0


class Scripted:
    simulated = True
    identity = "scripted-v1"

    def __init__(self, seed=17, script=None, compact=False):
        self.seed = seed
        self.script = script
        self.compact = compact

    def call(self, request, cancel):
        if cancel.is_set():
            return Reply(refused=True, error="cancelled")
        if self.script:
            return self.script(request, cancel)
        view = request.view
        rng = random.Random(digest([self.seed, request.actor, request.round]))
        if request.role in ("root", "group"):
            body = self.split(view)
        elif request.role == "receiver":
            body = self.receive(view)
        else:
            body = self.work(view, request.round, rng)
            if self.compact:
                self.compact_edit(view, body)
        tokens = 100 if request.role != "receiver" else 20
        return Reply(body, [dict(input=tokens // 2, output=tokens // 2)])

    @staticmethod
    def compact_edit(view, body):
        parent = view["parent"]
        text = view["artifacts"][parent["artifact"]]
        artifact = body["artifact"]
        if artifact == text:
            return
        start = 0
        while start < min(len(text), len(artifact)) and text[start] == artifact[start]:
            start += 1
        end = 0
        while end < min(len(text), len(artifact)) - start and text[-end - 1] == artifact[-end - 1]:
            end += 1
        old = text[start : len(text) - end]
        new = artifact[start : len(artifact) - end]
        if old and len(old) < len(text) and text.find(old) == text.rfind(old):
            body["artifact"] = None
            body["edit"] = dict(parent=parent["id"], replacements=[dict(old=old, new=new)])

    @staticmethod
    def split(view):
        families = [
            "coordinate descent",
            "block updates",
            "random perturbation",
            "greedy repair",
            "sparse edits",
            "local enumeration",
            "recombination",
            "progressive refinement",
        ]
        parent = view.get("direction", {}).get("representation", "candidate")
        rows = []
        for n in range(view["K"]):
            method = families[n % len(families)]
            rows.append(
                dict(
                    representation=f"{parent} / {method} {n+1}",
                    construction=f"Build from the parent using {method}",
                    improvement=f"Use instance feedback to prioritize {method}",
                )
            )
        return {"directions": rows}

    @staticmethod
    def receive(view):
        best = view["best"]
        rows = []
        combined = False
        for offer in view["offers"]:
            action, note = "ignore", None
            if not combined and offer["artifact"] != best["artifact"] and not offer["seen"]:
                combined = True
                action = "combine"
                note = "Transfer the reference coordinate that best reduces the median absolute error."
            rows.append(dict(slot=offer["slot"], action=action, reason="compare new material", note=note))
        return {"decisions": rows}

    @staticmethod
    def work(view, number, rng):
        base = view["parent"]
        text = view["artifacts"][base["artifact"]]
        try:
            values = parse(text)
            errors = [row["feedback"]["errors"] for row in base["feedback"]]
            residuals = list(map(median, zip(*errors, strict=True)))
            if not residuals or len(values) != len(residuals):
                raise ValueError
        except (ValueError, TypeError, KeyError, RecursionError):
            return dict(artifact=text, edit=None, summary="Keep baseline", change="No numeric feedback")
        axes = list(range(len(values)))
        rng.shuffle(axes)
        ref = view["reference"]
        if ref:
            other = parse(view["artifacts"][ref["artifact"]])
            axis = max(axes, key=lambda i: abs(residuals[i]) - abs(values[i] + residuals[i] - other[i]))
            if abs(values[axis] + residuals[axis] - other[axis]) < abs(residuals[axis]):
                values[axis] = other[axis]
            else:
                axis = max(axes, key=lambda i: abs(residuals[i]))
                values[axis] += round(residuals[axis])
            change = f"Repair coordinate {axis} using the reference and residuals"
        else:
            axis = axes[0]
            step = round(residuals[axis])
            if rng.randrange(5) == 0:
                step = -step or 1
            values[axis] += step
            change = f"Adjust coordinate {axis} by {step}"
        return dict(artifact=encode(values), edit=None, summary=f"Coordinate pass {number}", change=change)
