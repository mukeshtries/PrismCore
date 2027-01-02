"""Private workspaces, prompt rendering and the two kinds of worker round.

Every request is a pure function of the task and the track's recorded state, so replay rebuilds
the same prompt and files and compares them with what was stored.
"""

import re
from importlib.resources import files

from prismtrace.serialization import encode

from ..orchestration.policy import unified_diff_text
from ..orchestration.search import OFFER, OURS, better
from ..providers.base import Request
from .outline import outline
from .protocol import DIRECTION, EXPLORE, OPTIMIZE

PROMPTS = files("prismcore") / "prompts"
TEMPLATES = {
    name: (PROMPTS / f"{name}.md").read_text()
    for name in (
        "split",
        "receive",
        "explore",
        "optimize",
        "isolation",
        "recon",
        "redirect",
    )
}
FEEDBACK = "context/feedback.json"
ATTEMPTS = "context/attempts.jsonl"
COMBINED = "context/combined.jsonl"
IDEAS = "context/ideas.jsonl"
PATCH = "idea.patch"
ANALYSIS = "context/analysis.md"
LIMITS = "context/task_limits.json"
TEMPLATE = dict(root="split", group="split", receiver="receive", recon="recon", redirect="redirect")
EXPLORE_FIX = (
    "{last_step}Fix this same idea in `{artifact}`, and then stop. For this task, {metric}. "
    "The score to beat is {target}.\n\n"
    "`context/feedback.json` holds the evaluator's feedback for your last step. Fix only this idea; "
    "do not start a different idea. Edit `{artifact}` in place, then stop and say what you did. "
    "The harness will score `{artifact}` with the evaluator.\n\n"
    "# Final message\n\n"
    "- `summary`: the fix in one or two sentences.\n"
    "- `change`: what you changed in `{artifact}` and why. Do not put code in this message.\n"
)
OPTIMIZE_STEP = (
    "{last_step}Make one small change to improve `{artifact}`, and then stop. For this task, {metric}.\n\n"
    "`context/feedback.json` holds the evaluator's feedback for the current version. Edit `{artifact}` "
    "in place, then stop and say what you did. The harness will score `{artifact}` with the evaluator.\n\n"
    "# Final message\n\n"
    "- `summary`: the change in one or two sentences.\n"
    "- `change`: what you changed in `{artifact}` and why. Do not put code in this message.\n"
)
# The candidate fields each role may read. A new field stays hidden until it is listed here.
FIELDS = dict(
    worker=("id", "kind", "score", "status", "summary", "change", "owner"),
    receiver=("id", "score", "gain", "status", "summary", "change", "author", "direction", "slot"),
    idea=("id", "author", "score", "gain", "cost", "summary", "change"),
    redirect=("id", "kind", "score", "status", "summary", "change", "author", "direction", "slot"),
)
# What a worker is told about its direction, when it has one.
ASSIGNED = (
    "This is your track's approach. Other tracks explore different ones. How you pursue it is up to you, and "
    "if the evidence contradicts a part of it, depart from that part and say why in your final message."
)
# The one idea of an explore round that does not go on with anything.
NEW = (
    "Choose one new idea: a single change that you can state in one sentence. It follows the direction above, "
    f"and it is clearly different from every earlier attempt in `{ATTEMPTS}`. Another setting for something "
    "that was already tried is not a new idea."
)
OWNERS = {OURS: "your track's best candidate", OFFER: "the candidate offered to your track"}


def describe(direction):
    if not direction:
        return "None. The task statement is your only instruction."
    return "\n".join(f"- {name.capitalize()}: {direction[name]}" for name in DIRECTION)


def goal(metric):
    return "lower scores are better" if metric == "min" else "higher scores are better"


def record(role, candidate, **extra):
    """A candidate as the role may see it. A field that FIELDS does not list never reaches an agent."""
    known = vars(candidate) | extra
    return encode({name: known[name] for name in FIELDS[role] if name in known})


def inline(name, text):
    """A file as prompt text, in a fence longer than any run of backticks inside it."""
    fence = "`" * max(3, 1 + max(map(len, re.findall("`+", text)), default=0))
    return f"\n\n`{name}`:\n\n{fence}\n{text}\n{fence}"


def step_error(status, feedback):
    """Short error text for a non-ok evaluation, or None."""
    if status == "ok":
        return None
    for row in feedback or ():
        if not isinstance(row, dict) or row.get("status") == "ok":
            continue
        fb = row.get("feedback")
        if isinstance(fb, dict):
            for key in ("detail", "error", "message", "reason"):
                value = fb.get(key)
                if value is not None:
                    text = " ".join(str(value).split())
                    if text:
                        return text[:400]
        elif fb is not None:
            text = " ".join(str(fb).split())
            if text:
                return text[:400]
    return status


def last_step_message(last_step, artifact):
    """Opening text reporting the previous step's result: score or error, and kept or undone."""
    if not last_step:
        return ""
    status = last_step.get("status")
    score = last_step.get("score")
    error = last_step.get("error")
    kept = bool(last_step.get("kept"))
    decision = "kept" if kept else "undone"
    if status == "ok" and score is not None:
        outcome = f"score {score}"
    elif error:
        outcome = f"error ({status}): {error}" if status and status != error else f"error: {error}"
    else:
        outcome = f"error ({status or 'failed'})"
    line = f"Last step result: {outcome}; {decision}."
    if not kept and last_step.get("restored"):
        kept_score = last_step.get("kept_score")
        score_note = f" (score {kept_score})" if kept_score is not None else ""
        line += f" `{artifact}` has been restored to the last kept version{score_note}."
    return line + "\n\n"


class Context:
    """What each role sees. Every request is built by `request`, so no role can miss part of the task."""

    def __init__(self, task):
        self.task = task

    def request(
        self,
        role,
        actor,
        number,
        files=None,
        artifact=None,
        workspace="",
        kind=None,
        session=None,
        **fields,
    ):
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
        prompt = TEMPLATES[kind or TEMPLATE[role]].format(
            artifact=task.artifact, public_task=public, workspace=workspace, **fields
        )
        if agent:
            prompt += TEMPLATES["isolation"]
        return Request(role, actor, number, prompt, files or {}, artifact, agent, kind, session)

    def patch(self, candidate, candidates):
        """The exact change that a candidate's round made to the one it started from, if it had a round."""
        if candidate.start is None:
            return None
        start = candidates[candidate.start].artifact
        return unified_diff_text(start, candidate.artifact, self.task.artifact, None)

    @staticmethod
    def attempts(role, track):
        """Every attempt of the track, oldest first, one JSON object per line."""
        return "".join(record(role, c) + "\n" for c in track.history)

    def recon(self, limits=None):
        contents = {
            self.task.artifact: self.task.initial,
            LIMITS: encode(limits or {}),
        }
        return self.request("recon", "recon", 0, contents, metric=goal(self.task.metric))

    def split(self, role, actor, count, direction=None, analysis=None):
        parent = f"\n# Parent direction\n\n{describe(direction)}\n" if direction else ""
        if analysis:
            parent += f"\n# Task Analysis\n\n{analysis}\n"
        return self.request(role, actor, 0, K=count, parent_direction=parent)

    def redirect(self, track, frontier, metric, tracks, ideas, analysis=None):
        role, name = "redirect", self.task.artifact
        contents = {
            f"stalled/{name}": track.best.artifact,
            "stalled/record.json": record(role, track.best),
            ATTEMPTS: self.attempts(role, track),
            IDEAS: "".join(record("idea", idea.candidate, cost=idea.cost) + "\n" for idea in ideas),
        }
        workspace = ""
        if analysis:
            contents[ANALYSIS] = analysis
            workspace += f"- `{ANALYSIS}`: an analysis of the task, written before the search began.\n"
        for slot, candidate in frontier.items():
            contents[f"frontier/{slot}/{name}"] = candidate.artifact
            contents[f"frontier/{slot}/record.json"] = record(role, candidate, slot=slot)
        slots = ", ".join(frontier) if frontier else 'none (use "self")'
        return self.request(
            role,
            track.name,
            track.round + 1,
            contents,
            workspace=workspace,
            frontier_slots=slots,
            others="\n\n".join(
                f"Track {other.name}:\n{describe(other.direction)}"
                for other in tracks.values()
                if other is not track
            )
            or "None. This is the only track.",
            metric=goal(metric),
            direction=describe(track.direction),
        )

    def receiver(self, track, batch, metric, candidates, barred=(), analysis=None):
        """A barred offer may be combined, but the worker then starts from the track's own best."""
        role, name = "receiver", self.task.artifact
        contents = {
            f"best/{name}": track.best.artifact,
            "best/record.json": record(role, track.best),
            ATTEMPTS: self.attempts(role, track),
            COMBINED: "".join(encode(row) + "\n" for row in track.combined),
        }
        workspace = ""
        if analysis:
            contents[ANALYSIS] = analysis
            workspace += f"- `{ANALYSIS}`: an analysis of the task, written before the search began.\n"
        for slot, offer in batch.items():
            contents[f"offers/{slot}/{name}"] = offer.artifact
            contents[f"offers/{slot}/record.json"] = record(role, offer, slot=slot)
            if patch := self.patch(offer, candidates):
                contents[f"offers/{slot}/{PATCH}"] = patch
        starts = {
            slot: OFFER if slot not in barred and better(metric, offer.score, track.best.score) else OURS
            for slot, offer in batch.items()
        }
        return self.request(
            role,
            track.name,
            track.round + 1,
            contents,
            workspace=workspace,
            slots=", ".join(batch),
            starts=", ".join(f"{slot} {start}" for slot, start in starts.items()),
            metric=goal(metric),
            direction=describe(track.direction),
        )

    def evidence(self, track, parent):
        """What every worker round is given: the version it starts from and the history of its track."""
        seen = dict(id=parent.id, score=parent.score, status=parent.status, feedback=parent.feedback)
        return {
            self.task.artifact: parent.artifact,
            FEEDBACK: encode(seen),
            ATTEMPTS: self.attempts("worker", track),
        }

    def explore(
        self,
        track,
        parent,
        reference=None,
        note=None,
        owners=None,
        patch=None,
        *,
        analysis=None,
        last_attempt=None,
        last_diff=None,
        branch=None,
    ):
        """A round for one idea: a new one, the combination of two candidates, or an unfinished branch."""
        role, name = "worker", self.task.artifact
        contents, workspace, idea = self.evidence(track, parent), "", NEW
        if analysis:
            contents[ANALYSIS] = analysis
            workspace += f"- `{ANALYSIS}`: an analysis of the task, written before the search began.\n"
        if last_attempt is not None and last_attempt.id != parent.id:
            if last_attempt.artifact:
                contents[f"context/last_attempt/{name}"] = last_attempt.artifact
            contents["context/last_attempt/record.json"] = record(role, last_attempt)
            if last_diff:
                contents["context/last_attempt/diff.patch"] = last_diff
            workspace += (
                f"- `context/last_attempt/`: the track's previous attempt, which is not the one you start from "
                f"(`{last_attempt.id}`, score={last_attempt.score}, status={last_attempt.status}).\n"
            )
        if branch is not None:
            best = track.best
            contents[f"context/track_best/{name}"] = best.artifact
            contents["context/track_best/record.json"] = record(role, best)
            workspace += (
                f"- `context/track_best/{name}` and `context/track_best/record.json`: your track's current "
                f"best candidate (`{best.id}`, score={best.score}).\n"
            )
            label = "combination" if branch.kind == "combine" else "rewrite"
            idea = (
                f"Your idea is already chosen: continue the unfinished {label} in `{name}` (`{parent.id}`, "
                f"score={parent.score}, status={parent.status}). It has not beaten your track's best "
                f"(`{best.id}`, score={best.score}) yet. Counting this round, it has {branch.remaining} "
                "round(s) left to do so before the track returns to its best."
            )
        if reference:
            start, other = owners
            contents[f"reference/{name}"] = reference.artifact
            contents["reference/record.json"] = record(role, reference, owner=other)
            contents["reference/note.md"] = note
            workspace += (
                f"- `reference/{name}`, `reference/record.json` and `reference/note.md`: the other "
                "candidate of this round's combination, its record, and the note that comes with them.\n"
            )
            if patch:
                contents[f"reference/{PATCH}"] = patch
                workspace += (
                    f"- `reference/{PATCH}`: the exact change that the round behind {other} made to the candidate "
                    "it started from.\n"
                )
            idea = (
                "Your idea is already chosen: combine these two candidates into one that beats both.\n\n"
                f"- `{name}` is {start}, {OWNERS[start]}. Edit this file.\n"
                f"- `reference/{name}` is {other}, {OWNERS[other]}. It is for reading.\n\n"
                "This note comes with them. Nobody has tested what it suggests, and how to use it is your "
                f"decision:\n\n{note}"
            )
        code = {name: parent.artifact}
        if reference:
            code[f"reference/{name}"] = reference.artifact
        return self.request(
            role,
            track.name,
            track.round + 1,
            contents,
            name,
            workspace,
            EXPLORE,
            metric=goal(self.task.metric),
            direction=describe(track.direction) + (f"\n\n{ASSIGNED}" if track.direction else ""),
            idea=idea,
            # Sorted, because a replayed task lists its files in the order of the log.
            outline=outline(code | dict(sorted(self.task.support.items()))),
        )

    def explore_fix(self, track, open_round):
        """A follow-up fix step of an explore round, in the same workspace and session."""
        name = self.task.artifact
        last = open_round.last_step or {}
        seen = dict(
            step=last.get("step"),
            score=last.get("score"),
            status=last.get("status"),
            feedback=open_round.last_feedback,
        )
        if last.get("error"):
            seen["error"] = last["error"]
        prompt = (
            EXPLORE_FIX.format(
                last_step=last_step_message(open_round.last_step, name),
                artifact=name,
                metric=goal(self.task.metric),
                target=open_round.base.score,
            )
            + TEMPLATES["isolation"]
        )
        return Request(
            "worker",
            track.name,
            open_round.round,
            prompt,
            {FEEDBACK: encode(seen)},
            name,
            True,
            EXPLORE,
            open_round.session,
            step=open_round.step,
        )

    def optimize(self, track):
        """Step 1 of an optimize round from the track's best version, by the agent that made it."""
        best = track.best
        return self.request(
            "worker",
            track.name,
            track.round + 1,
            self.evidence(track, best),
            self.task.artifact,
            "",
            OPTIMIZE,
            best.session,
            last_step=last_step_message(best.last_step, self.task.artifact),
            metric=goal(self.task.metric),
            version=best.id,
            score=best.score,
        )

    def optimize_step(self, track, open_round):
        """A follow-up step of an optimize round, in the same workspace and session."""
        name = self.task.artifact
        seen = dict(
            id=open_round.kept_label,
            score=open_round.kept_score,
            status=open_round.kept_status,
            feedback=open_round.kept_feedback,
        )
        if open_round.last_step:
            seen["last_step"] = open_round.last_step
        prompt = (
            OPTIMIZE_STEP.format(
                last_step=last_step_message(open_round.last_step, name),
                artifact=name,
                metric=goal(self.task.metric),
            )
            + TEMPLATES["isolation"]
        )
        return Request(
            "worker",
            track.name,
            open_round.round,
            prompt,
            {name: open_round.kept_artifact, FEEDBACK: encode(seen)},
            name,
            True,
            OPTIMIZE,
            open_round.session,
            step=open_round.step,
        )


class Worker:
    """Override context, generation or assignment policy independently."""

    def __init__(self, context):
        self.context = context

    def assignment(self, track, candidates, policy, kind, analysis=None):
        """The request of a track's next round (step 1), the version it starts from, and its reference."""
        if kind == OPTIMIZE:
            return self.context.optimize(track), track.best, None
        parent, ref, note, owners, branch = policy.select(track)
        # A worker that starts from the offer has its idea already.
        patch = self.context.patch(ref, candidates) if owners == (OURS, OFFER) else None
        last = policy.last_attempt.get(track.name)
        last_diff = None
        if last is not None and last.id != parent.id and last.artifact and last.parent in candidates:
            before = candidates[last.parent].artifact
            if before:
                last_diff = unified_diff_text(before, last.artifact, self.context.task.artifact)
        request = self.context.explore(
            track,
            parent,
            ref,
            note,
            owners,
            patch,
            analysis=analysis,
            last_attempt=last,
            last_diff=last_diff,
            branch=branch,
        )
        return request, parent, ref

    def next_step(self, track, open_round):
        """The request of step 2+ within an open worker round."""
        if open_round.kind == OPTIMIZE:
            return self.context.optimize_step(track, open_round)
        return self.context.explore_fix(track, open_round)

    def generate(self, provider, request, cancel, root=None):
        return provider.call(request, cancel, root)
