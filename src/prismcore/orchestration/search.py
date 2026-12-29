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
    seen: set = field(default_factory=set)
    queue: list = field(default_factory=list)
    served: bool = False
    busy: bool = False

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
        self.nodes = [p for d in range(cfg.depth) for p in product(range(cfg.k), repeat=d)]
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


def decide(track, batch, response, metric):
    actions = validate_decisions(response, batch)
    if track.pair is not None:
        raise ValueError("unconsumed combination")
    for slot, offer in batch.items():
        track.seen.add(offer.artifact)
        if actions[slot]["action"] == "adopt":
            track.record(offer, metric, imported=True)
    for slot, action in actions.items():
        if action["action"] == "combine":
            other = batch[slot]
            if track.best.artifact == other.artifact:
                return "redundant"
            start, ref, owners = track.best, other, (OURS, OFFER)
            if better(metric, other.score, track.best.score):
                start, ref, owners = other, track.best, (OFFER, OURS)
            track.pair = (start, ref, action["note"], owners)
            return "combine"
    return "applied"


def select(track):
    pair = track.pair
    track.pair = None
    return pair or (track.best, None, None, None)
