"""Pure coordination policy. All paths are tuples of zero-based child indices."""

from dataclasses import dataclass, field
from itertools import product
from math import isfinite

from ..workers.protocol import validate_decisions

# The owners of a combination's two candidates: the track's own best, whoever wrote it, and the offered one.
OURS, OFFER = "OURS", "OFFER"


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
    kind: str | None = None  # Whether an explore or an optimize round made it.
    session: str | None = None  # The saved session of the agent that made it.
    last_step: dict | None = None  # Result of the last step of the round that made it.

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
    def __init__(self, cfg):
        # The upper orchestrators.
        self.nodes = [p for d in range(cfg.depth) for p in product(range(cfg.k), repeat=d)]
        paths = list(product(range(cfg.k), repeat=cfg.depth))
        self.leaves = [".".join(str(n + 1) for n in p) or "solo" for p in paths]
        self.paths = dict(zip(self.leaves, paths, strict=True))


def decide(track, batch, response, metric, barred=()):
    """Apply one decision per slot. A combination starts from the stronger candidate, except that a
    barred offer is never the starting one."""
    actions = validate_decisions(response, batch)
    if track.pair is not None:
        raise ValueError("unconsumed combination")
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
