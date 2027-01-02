"""Pure coordination policy. All paths are tuples of zero-based child indices."""

from dataclasses import dataclass, field
from itertools import product
from math import isfinite

from ..workers.protocol import ACTIONS, validate_decisions

# The owners of a combination's two candidates: the track's own best, whoever wrote it, and the offered one.
OURS, OFFER = "OURS", "OFFER"
# The generic instruction of a combination that no orchestrator wrote.
NOTE = "Combine the strengths of OURS and OFFER in one candidate."


def better(metric, a, b):
    if a is None:
        return False
    return b is None or (a < b if metric == "min" else a > b)


def gained(metric, score, start):
    """How much better a score is than the one it started from, negative when it is worse."""
    if score is None or start is None:
        return None
    return start - score if metric == "min" else score - start


def family(candidates, candidate):
    """The first candidate of the line that this one continues, or None for the initial artifact.

    Every track starts a line of its own. A combination belongs to the line of its starting candidate.
    """
    if candidate.parent is None:
        return None
    while candidate.parent != "initial":
        candidate = candidates[candidate.parent]
    return candidate.id


@dataclass(frozen=True)
class Candidate:
    id: str
    artifact: str
    score: float | None
    author: str
    direction: dict
    summary: str
    change: str
    feedback: list
    status: str = "ok"
    parent: str | None = None
    reference: str | None = None
    evaluation: str | None = None
    # The candidate that its gain is measured from, which is the parent unless the round went on with an
    # unfinished branch.
    start: str | None = None
    gain: float | None = None

    def __post_init__(self):
        if self.score is not None and (type(self.score) not in (int, float) or not isfinite(self.score)):
            raise ValueError("invalid score")


@dataclass
class Track:
    name: str
    direction: dict
    best: Candidate
    history: list = field(default_factory=list)
    pair: tuple | None = None
    round: int = 0
    spent: int = 0  # Tokens charged to this track since it last started from another one.
    cost: int = 0  # Tokens charged to this track since its last round ended.
    queue: list = field(default_factory=list)
    served: bool = False
    busy: bool = False
    # The initial artifact, and every one its orchestrator decided on.
    judged: set = field(default_factory=set)
    combined: list = field(default_factory=list)  # What each combination brought across and gained.

    def fresh(self, batch):
        """The offers whose code the track has neither decided on nor held."""
        known = self.judged | {c.artifact for c in self.history} | {self.best.artifact}
        return {slot: offer for slot, offer in batch.items() if offer.artifact not in known}

    def record(self, candidate, metric, imported=False):
        self.history.append(candidate)
        if not imported:
            self.round += 1
            self.served = False
        if better(metric, candidate.score, self.best.score):
            self.best = candidate
            return True
        return False


class Tree:
    def __init__(self, cfg, names=None):
        self.cfg = cfg
        # The upper orchestrators. Without directions there is nothing for them to do.
        depth = cfg.depth if cfg.directions else 0
        self.nodes = [p for d in range(depth) for p in product(range(cfg.k), repeat=d)]
        paths = list(product(range(cfg.k), repeat=cfg.depth))
        self.leaves = names or [".".join(str(n + 1) for n in p) or "solo" for p in paths]
        self.paths = dict(zip(self.leaves, paths, strict=True))
        if len(self.paths) != len(paths):
            raise ValueError("duplicate track IDs")

    def offers(self, name, snapshot, levels, metric):
        path = self.paths[name]
        batch = {}
        for level in levels:
            depth = len(path) - level
            for sibling in range(self.cfg.k):
                if sibling == path[depth]:
                    continue
                prefix = path[:depth] + (sibling,)
                sources = [n for n in sorted(snapshot) if self.paths[n][: depth + 1] == prefix]
                best = None
                for source in sources:
                    c = snapshot[source]
                    if (
                        c
                        and c.score is not None
                        and (best is None or better(metric, c.score, batch[best].score))
                    ):
                        if best is not None:
                            del batch[best]
                        batch[source] = c
                        best = source
        return batch

    def group(self, source, receiver):
        a, b = self.paths[source], self.paths[receiver]
        depth = next(i for i, (x, y) in enumerate(zip(a, b)) if x != y)
        return ".".join(str(i + 1) for i in a[: depth + 1])


class Schedule:
    def __init__(self, tree, metric="min"):
        self.tree = tree
        self.metric = metric
        self.times = tree.cfg.milestones()
        self.consumed = set()
        self.offset = 0

    def runs(self, track):
        return True

    def cross(self, tokens, tracks):
        cfg = self.tree.cfg
        if not tracks or tokens >= cfg.tokens:
            return []
        progress = (
            tokens * 100 if cfg.schedule == "tokens" else min(t.round for t in tracks.values()) - self.offset
        )
        scale = cfg.tokens if cfg.schedule == "tokens" else 1
        events = []
        for time, levels in self.times.items():
            if time in self.consumed or progress < time * scale:
                continue
            self.consumed.add(time)
            snapshot = {name: t.best for name, t in tracks.items()}
            batches = {
                name: self.tree.offers(name, snapshot, levels, self.metric)
                for name, t in tracks.items()
                if t.round < cfg.rounds
            }
            events.append(dict(time=time, batches=batches))
        return events


def rule(policy, track, batch, metric):
    """The decisions of a track without an orchestrator, for the paper's two ablations.

    score: every offer joins the track, which continues from one only if it scores highest.
    combine: the best offer is combined when it beats the track's best. The others are ignored.
    """
    actions = dict.fromkeys(batch, "adopt" if policy == "score" else "ignore")
    if policy == "combine":
        top = None
        for slot, offer in batch.items():
            if top is None or better(metric, offer.score, batch[top].score):
                top = slot
        if better(metric, batch[top].score, track.best.score):
            actions[top] = "combine"
    rows = [
        dict(slot=slot, action=action, reason="rule", note=NOTE if action == "combine" else None)
        for slot, action in actions.items()
    ]
    return {"decisions": rows}


def decide(track, batch, response, metric, allowed=ACTIONS, barred=()):
    """Apply one decision per slot. A combination starts from the stronger candidate, except that a
    barred offer is never the starting one."""
    actions = validate_decisions(response, batch, allowed)
    if track.pair is not None:
        raise ValueError("unconsumed combination")
    for slot, offer in batch.items():
        if actions[slot]["action"] == "adopt":
            track.record(offer, metric, imported=True)
    for slot, action in actions.items():
        if action["action"] == "combine":
            other = batch[slot]
            if track.best.artifact == other.artifact:
                return "redundant"
            start, ref, owners = track.best, other, (OURS, OFFER)
            if slot not in barred and better(metric, other.score, track.best.score):
                start, ref, owners = other, track.best, (OFFER, OURS)
            track.pair = (start, ref, action["note"], owners)
            return "combine"
    return "applied"


def select(track):
    pair = track.pair
    track.pair = None
    return pair or (track.best, None, None, None)
