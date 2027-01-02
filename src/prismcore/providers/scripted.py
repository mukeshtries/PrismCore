"""Deterministic offline provider. It works on the request's files in a real private directory."""

import random
import re
import tempfile
from pathlib import Path
from statistics import median

from prismtrace.serialization import digest, encode, parse

from ..workers.protocol import OPTIMIZE
from ..workers.worker import LOOPS
from .base import SESSION, Reply, collect, prepare, reopen, saved, unstarted

FAMILIES = (
    "coordinate descent",
    "block updates",
    "random perturbation",
    "greedy repair",
    "sparse edits",
    "local enumeration",
    "recombination",
    "progressive refinement",
)


class Scripted:
    """A script is called as script(request, work, cancel). It may return a Reply, or None for the default.

    `work` is the call's private directory, or None for a tool-free call. A script edits the artifact
    file there, exactly as an agent would. The session of a worker is one file, with a line for every try
    that the agent remembers.
    """

    simulated = True
    identity = "scripted-v3"

    def __init__(self, seed=17, script=None):
        self.seed = seed
        self.script = script

    def call(self, request, cancel, root=None):
        if cancel.is_set():
            return unstarted(request, root, refused=True, error="cancelled", fault="interrupted")
        if not request.agent:
            reply = self.script(request, None, cancel) if self.script else None
            reply = reply or Reply(self.split(request.prompt), [dict(input=50, output=50)])
            if reply.error and not reply.fault:
                reply.fault = "interrupted" if reply.error == "interrupted" or reply.refused else "output"
            return reply
        owned = root is None
        tmp = tempfile.TemporaryDirectory() if owned else None
        try:
            root = Path(tmp.name).resolve() if owned else Path(root)
            work, kept = prepare(request, root / "work"), root / SESSION
            if request.artifact:
                reopen(request, kept)
                with (kept / "memory.txt").open("a") as memory:
                    memory.write(f"{request.kind} {request.actor}:{request.round}\n")
            reply = self.script(request, work, cancel) if self.script else None
            if reply is None and request.role == "recon":
                reply = Reply(self.recon(work), [dict(input=30, output=30)])
            elif reply is None and request.role == "redirect":
                reply = Reply(self.redirect(request, work), [dict(input=20, output=20)])
            elif reply is None and request.role == "receiver":
                reply = Reply(self.receive(request.prompt, work), [dict(input=10, output=10)])
            elif reply is None:
                rng = random.Random(digest([self.seed, request.actor, request.round]))
                play = self.optimize if request.kind == OPTIMIZE else self.explore
                reply = Reply(play(request, work, rng), [dict(input=50, output=50)])
            reply.workspace = reply.workspace or str(work)
            if request.artifact:
                reply.artifact, reply.artifact_error = collect(request, work)
                reply.session = saved(kept)
            if reply.error and not reply.fault:
                reply.fault = "interrupted" if reply.error == "interrupted" or reply.refused else "output"
            return reply
        finally:
            if tmp:
                tmp.cleanup()

    @staticmethod
    def split(prompt):
        count = int(re.match(r"Generate (\d+) distinct", prompt)[1])
        parent = re.search(r"^- Representation: (.*)$", prompt, re.MULTILINE)
        parent = parent[1] if parent else "candidate"
        rows = []
        for n in range(count):
            method = FAMILIES[n % len(FAMILIES)]
            rows.append(
                dict(
                    representation=f"{parent} / {method} {n + 1}",
                    construction=f"Build from the parent using {method}",
                    improvement=f"Use instance feedback to prioritize {method}",
                )
            )
        return {"directions": rows}

    @staticmethod
    def recon(work):
        limits = parse((work / "context/task_limits.json").read_text())
        return dict(
            bottlenecks="Baseline exhibits high per-instance residual error across coordinates.",
            opportunities=f"Explore orthogonal update strategies and compile-time search within limits {limits}.",
            brief=f"Focus on primary residual bottlenecks and build-time optimization (limits={limits}).",
        )

    @classmethod
    def redirect(cls, request, work):
        frontier_dir = work / "frontier"
        slots = sorted(p.name for p in frontier_dir.iterdir() if p.is_dir()) if frontier_dir.exists() else []
        seed = slots[0] if slots else "self"
        method = FAMILIES[request.round % len(FAMILIES)]
        return dict(
            diagnosis="Track plateaued under its previous direction.",
            direction=dict(
                representation=f"redirected {request.actor} / {method} r{request.round}",
                construction=f"Rebuild around {method} from frontier insight",
                improvement=f"Target remaining residual error with {method}",
            ),
            seed=seed,
        )

    @staticmethod
    def code(folder):
        """The candidate file of a best or offer folder: the one file beside its record."""
        return next(p for p in sorted(folder.rglob("*")) if p.is_file() and p != folder / "record.json")

    @classmethod
    def receive(cls, prompt, work):
        best = cls.code(work / "best").read_text()
        slots = re.search(r"^Slots: (.*)$", prompt, re.MULTILINE)[1].split(", ")
        rows = []
        combined = False
        for slot in slots:
            folder = work / "offers" / slot
            action, note = "ignore", None
            if not combined and cls.code(folder).read_text() != best:
                combined = True
                action = "combine"
                note = "Transfer the reference coordinate that best reduces the median absolute error."
            rows.append(dict(slot=slot, action=action, reason="compare new material", note=note))
        return {"decisions": rows}

    @staticmethod
    def measured(path, work):
        """The values of a candidate and how far each one is off, or None without numeric feedback."""
        try:
            values = parse(path.read_text())
            feedback = parse((work / "context/feedback.json").read_text())["feedback"]
            errors = [row["feedback"]["errors"] for row in feedback]
            residuals = list(map(median, zip(*errors, strict=True)))
            return (values, residuals) if residuals and len(values) == len(residuals) else None
        except (ValueError, TypeError, KeyError, RecursionError):
            return None

    @classmethod
    def optimize(cls, request, work, rng):
        """Five loops: move one coordinate, and keep the move only if the error gets smaller."""
        path = work / request.artifact
        known = cls.measured(path, work)
        if known is None:
            return dict(summary="Keep the version", change="No numeric feedback")
        values, residuals = known
        loops = []
        for number in range(1, LOOPS + 1):
            axis, step = rng.randrange(len(values)), rng.choice((-1, 1))
            better = abs(residuals[axis] - step) < abs(residuals[axis])
            if better:
                values[axis] += step
                residuals[axis] -= step
                path.write_text(encode(values))
            loops.append(f"{number}. coordinate {axis} by {step}: {'kept' if better else 'undone'}")
        return dict(summary=f"Optimized in {LOOPS} loops", change=", ".join(loops))

    @classmethod
    def explore(cls, request, work, rng):
        path = work / request.artifact
        known = cls.measured(path, work)
        if known is None:
            return dict(summary="Keep baseline", change="No numeric feedback")
        values, residuals = known
        axes = list(range(len(values)))
        rng.shuffle(axes)
        reference = work / "reference" / request.artifact
        if reference.exists():
            other = parse(reference.read_text())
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
        path.write_text(encode(values))
        return dict(summary=f"Coordinate pass {request.round}", change=change)
