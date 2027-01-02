"""Adaptive orchestration policy: what a round was worth, and what follows from it.

One measure drives the search: how much a round gained over its starting candidate for the tokens it
cost, compared with the other rounds of the run. It decides which track runs first, when a track looks
at the ideas of others, when an idea is shared at once and when a track changes its direction. Pure
policy with no provider, evaluator or storage dependencies.
"""

import difflib
import math
from collections import Counter
from dataclasses import dataclass
from statistics import median

from .search import better
from .search import select as base_select

DIFF_LINES = 200
# What a round was worth.
WEAK, ORDINARY, BREAKTHROUGH = "weak", "ordinary", "breakthrough"


def changed_line_ratio(before, after):
    """Symmetric line-change fraction in [0, 1] between two artifact strings."""
    old, new = Counter(before.splitlines()), Counter(after.splitlines())
    total = old.total() + new.total()
    if not total:
        return 0.0
    common = (old & new).total()
    return 1.0 - (2 * common / total)


def unified_diff_text(before, after, name, max_lines=DIFF_LINES):
    """Compact unified diff between two artifact strings. `max_lines` of None keeps every line."""
    lines = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile=f"a/{name}",
            tofile=f"b/{name}",
            lineterm="",
        )
    )
    if max_lines is None or len(lines) <= max_lines:
        return "\n".join(lines) + ("\n" if lines else "")
    kept = lines[:max_lines]
    kept.append(f"... ({len(lines) - max_lines} more diff lines omitted)")
    return "\n".join(kept) + "\n"


@dataclass(frozen=True)
class SpeculativeBranch:
    candidate: object
    remaining: int
    kind: str  # "rewrite" or "combine"
    origin_best_id: str


@dataclass(frozen=True)
class Idea:
    """A candidate whose round was worth it, with what the round gained and what it cost in tokens."""

    candidate: object
    gain: float
    cost: int


class AdaptivePolicy:
    """Measures every round, and holds the ideas, the grace branches and the one-round memory."""

    def __init__(self, cfg, metric):
        self.cfg = cfg
        self.metric = metric
        self.rewards = {}  # Per track: exponentially weighted worth of its rounds in [0, 1].
        self.weak = {}  # Per track: weak rounds in a row.
        self.gains, self.rates = [], []  # Of the rounds the next one is compared with.
        self.ideas = []
        self.parents = {}  # Per candidate: the id of the one its round started from.
        self.signals = []  # The weak rounds and breakthroughs that no exchange has answered yet.
        self.speculative = {}  # Per track: active SpeculativeBranch or None.
        self.last_attempt = {}  # Per track: immediate previous worker Candidate (temporary 1-round memory).
        self.redirects = 0

    def reset_for_fork(self):
        """Keep what the search learned. Only the redirect count and open signals belong to a segment."""
        self.redirects = 0
        self.signals = []

    def in_speculative(self, name):
        return self.speculative.get(name) is not None

    def measure(self, gain, cost, improved, first, leads):
        """What a round was worth, compared with the earlier rounds of the run that gained something.

        A first round starts from the initial candidate. Its gain says nothing about later ones, so it is
        never compared. Until there are as many rounds to compare with as tracks, only a round without a
        gain is weak. The comparison is relative, so the unit and the scale of the score do not matter.
        """
        if not improved:
            return WEAK
        if first or len(self.gains) < self.cfg.tracks():
            return ORDINARY
        if leads and gain >= self.cfg.worth * median(self.gains):
            return BREAKTHROUGH
        return WEAK if gain / max(cost, 1) * self.cfg.worth < median(self.rates) else ORDINARY

    def reward(self, gain, cost, improved, first):
        """The worth of a round in [0, 1). One that is as good as the median earns a half."""
        if not improved:
            return 0.0
        if first or not self.rates:
            return 0.5
        rate = gain / max(cost, 1)
        return rate / (rate + median(self.rates))

    def priority(self, track, tracks):
        """UCB1 priority over the recency-weighted worth of a track's rounds. Higher runs first."""
        if track.round == 0:
            return math.inf
        total_rounds = sum(t.round for t in tracks.values())
        mean = self.rewards.get(track.name, 0.0)
        bonus = self.cfg.explore_weight * math.sqrt(math.log(total_rounds + 1) / (track.round + 1))
        return mean + bonus

    def order(self, ready_tracks, tracks):
        """Order ready tracks by UCB priority, breaking ties deterministically by (round, name)."""
        return sorted(ready_tracks, key=lambda t: (-self.priority(t, tracks), t.round, t.name))

    def stalled(self, track):
        """Whether the track has had its weak rounds in a row and a redirection is allowed."""
        if not self.cfg.directions or self.weak.get(track.name, 0) < self.cfg.stall_rounds:
            return False
        return self.cfg.max_redirects is None or self.redirects < self.cfg.max_redirects

    def should_redirect(self, track):
        """Whether a stalled track changes its direction now. It finishes a branch or a combination first."""
        return self.stalled(track) and track.pair is None and not self.in_speculative(track.name)

    def frontier(self, track, others):
        """The best candidates of other tracks that beat this track's own, one per artifact, best first."""
        ranked = []
        for _, other in sorted(others.items()):
            if other is track or not better(self.metric, other.best.score, track.best.score):
                continue
            pos = 0
            while pos < len(ranked) and not better(self.metric, other.best.score, ranked[pos].best.score):
                pos += 1
            ranked.insert(pos, other)
        chosen, seen = {}, set()
        for other in ranked:
            if other.best.artifact not in seen and len(chosen) < self.cfg.k:
                seen.add(other.best.artifact)
                chosen[other.name] = other.best
        return chosen

    def unseen(self, track, ideas):
        """The ideas of other tracks that this one does not have: the largest of each track, K at most."""
        known = {offer.artifact for _, batch in track.queue for offer in batch.values()}
        line, cid = set(), track.best.id
        while cid is not None:
            line.add(cid)
            cid = self.parents.get(cid)
        chosen = {}
        # The sort is stable, so the earlier of two equal gains comes first.
        for idea in sorted(ideas, key=lambda idea: -idea.gain):
            offer = idea.candidate
            if offer.author == track.name or offer.author in chosen or offer.id in line:
                continue
            if offer.artifact in known or not track.fresh({offer.author: offer}):
                continue
            known.add(offer.artifact)
            chosen[offer.author] = offer
            if len(chosen) == self.cfg.k:
                break
        return chosen

    def mark_redirected(self, track):
        """Count a completed or attempted redirection. The track starts counting weak rounds again."""
        self.redirects += 1
        self.weak[track.name] = 0
        self.speculative[track.name] = None

    def note_adoption(self, track):
        """An imported candidate became the track's best, so its branch and its weak rounds are over."""
        self.speculative[track.name] = None
        self.weak[track.name] = 0

    def record_attempt(
        self, track, candidate, parent, reference, base, cost, local_gain, leads, cut_off=False
    ):
        """Measure a round and update everything that follows from it. Returns what the round was worth.

        `base` is the candidate the gain is measured from, and `leads` says whether the result is the best
        of the run. A round that the provider broke is not measured, and the result is then None.
        """
        name = track.name
        self.last_attempt[name] = candidate
        self.parents[candidate.id] = parent.id
        worth = None
        if candidate.status != "provider_error" or cut_off:
            gain, first = candidate.gain, base.parent is None
            improved = better(self.metric, candidate.score, base.score)
            worth = self.measure(gain, cost, improved, first, leads)
            reward, decay = self.reward(gain, cost, improved, first), self.cfg.reward_decay
            self.rewards[name] = decay * self.rewards.get(name, reward) + (1.0 - decay) * reward
            self.weak[name] = self.weak.get(name, 0) + 1 if worth == WEAK else 0
            if improved and not first:
                self.gains.append(gain)
                self.rates.append(gain / max(cost, 1))
                if worth == BREAKTHROUGH or (worth == ORDINARY and reference is None):
                    self.ideas.append(Idea(candidate, gain, cost))
            if worth != ORDINARY:
                self.signals.append((worth, candidate))
        self.branch(track, candidate, parent, reference, local_gain, cut_off)
        return worth

    def branch(self, track, candidate, parent, reference, local_gain, cut_off):
        """Open, continue or close the grace branch of a round that did not beat the track's best."""
        name = track.name
        if local_gain:
            self.speculative[name] = None
            return
        active = self.speculative.get(name)
        has_artifact = bool(candidate.artifact)
        edited = has_artifact and candidate.artifact != parent.artifact
        if active is not None:
            if active.remaining > 1 and edited:
                self.speculative[name] = SpeculativeBranch(
                    candidate=candidate,
                    remaining=active.remaining - 1,
                    kind=active.kind,
                    origin_best_id=active.origin_best_id,
                )
            else:
                self.speculative[name] = None
            return

        if reference is not None:
            if self.cfg.combine_grace > 0 and has_artifact:
                self.speculative[name] = SpeculativeBranch(
                    candidate=candidate,
                    remaining=self.cfg.combine_grace,
                    kind="combine",
                    origin_best_id=track.best.id,
                )
            return

        if self.cfg.speculative_grace > 0 and edited:
            ratio = changed_line_ratio(parent.artifact, candidate.artifact)
            if cut_off or ratio >= self.cfg.speculative_edit_ratio:
                self.speculative[name] = SpeculativeBranch(
                    candidate=candidate,
                    remaining=self.cfg.speculative_grace,
                    kind="rewrite",
                    origin_best_id=track.best.id,
                )

    def select(self, track):
        """Choose (parent, reference, note, owners, branch) for the track's next worker round."""
        branch = self.speculative.get(track.name)
        if branch is not None:
            return branch.candidate, None, None, None, branch
        parent, ref, note, owners = base_select(track)
        return parent, ref, note, owners, None


class Progress:
    """Exchanges when the measure asks for one, in place of a clock.

    A track whose round was weak is offered the ideas it has not seen, unless it is about to change its
    direction. A breakthrough is offered to every other track. An event is named after the round that
    caused it.
    """

    offset = 0

    def __init__(self, policy):
        self.policy = policy

    def runs(self, track):
        return True

    def cross(self, tokens, tracks):
        policy, events = self.policy, []
        signals, policy.signals = policy.signals, []
        for trigger, candidate in signals:
            author = tracks[candidate.author]
            if trigger == BREAKTHROUGH:
                receivers = [track for track in tracks.values() if track is not author]
                ideas = [idea for idea in policy.ideas if idea.candidate is candidate]
            else:
                receivers, ideas = [] if policy.stalled(author) else [author], policy.ideas
            batches = {t.name: policy.unseen(t, ideas) for t in receivers if t.round < policy.cfg.rounds}
            batches = {name: batch for name, batch in batches.items() if batch}
            if batches:
                events.append(dict(time=candidate.id, trigger=trigger, batches=batches))
        return events
