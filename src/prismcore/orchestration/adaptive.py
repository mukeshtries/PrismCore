"""Adaptive orchestration policy: UCB compute allocation, speculative branching and dynamic redirection.

Pure policy with no provider, evaluator or storage dependencies. All parameters come from `Config`
or are derived dynamically from observed run progress rather than hardcoded phase cutoffs.
"""

import difflib
import math
from collections import Counter
from dataclasses import dataclass

from .search import better
from .search import select as base_select

DIFF_LINES = 200


def changed_line_ratio(before, after):
    """Symmetric line-change fraction in [0, 1] between two artifact strings."""
    old, new = Counter(before.splitlines()), Counter(after.splitlines())
    total = old.total() + new.total()
    if not total:
        return 0.0
    common = (old & new).total()
    return 1.0 - (2 * common / total)


def unified_diff_text(before, after, name, max_lines=DIFF_LINES):
    """Compact unified diff between two artifact strings, capped cleanly by line count."""
    lines = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile=f"a/{name}",
            tofile=f"b/{name}",
            lineterm="",
        )
    )
    if len(lines) <= max_lines:
        return "\n".join(lines) + ("\n" if lines else "")
    kept = lines[:max_lines]
    kept.append(f"... ({len(lines) - max_lines} more diff lines omitted)")
    return "\n".join(kept) + "\n"


def normalized_reward(metric, parent_score, score, status):
    """Scale-invariant reward in [0, 1] for one worker attempt."""
    if status != "ok" or score is None or parent_score is None:
        return 0.0
    if not better(metric, score, parent_score):
        return 0.0
    relative = abs(score - parent_score) / max(abs(parent_score), 1.0)
    return 0.5 + 0.5 * min(1.0, relative)


@dataclass(frozen=True)
class SpeculativeBranch:
    candidate: object
    remaining: int
    kind: str  # "rewrite" or "combine"
    origin_best_id: str


class AdaptivePolicy:
    """Data-driven track scheduling, speculative grace branches, temporary memory and stall redirection."""

    def __init__(self, cfg, metric):
        self.cfg = cfg
        self.metric = metric
        self.rewards = {}  # Per track: exponentially-weighted improvement rate in [0, 1].
        self.idle = {}  # Per track: consecutive worker rounds without a local best gain.
        self.since_gain = {}  # Per track: rounds elapsed since last local gain (for cadence).
        self.last_redirect = {}  # Per track: track.round when last redirected.
        self.speculative = {}  # Per track: active SpeculativeBranch or None.
        self.last_attempt = {}  # Per track: immediate previous worker Candidate (temporary 1-round memory).
        self.intervals = []  # Observed rounds-between-improvements across all tracks.
        self.redirects = 0

    def reset_for_fork(self):
        """Keep learned track states; only reset segment-scoped redirect counter on fork."""
        self.redirects = 0

    def in_speculative(self, name):
        return self.speculative.get(name) is not None

    def cadence(self):
        """Observed mean rounds per local improvement across the run, at least 1.0."""
        if not self.intervals:
            return 1.0
        return max(1.0, sum(self.intervals) / len(self.intervals))

    def stall_threshold(self):
        """Consecutive idle rounds before a track qualifies for dynamic redirection."""
        if self.cfg.stall_rounds is not None:
            return self.cfg.stall_rounds
        return max(1, math.ceil(self.cfg.stall_factor * self.cadence()))

    def cooldown_rounds(self):
        """Minimum worker rounds after a redirection before the same track may redirect again."""
        if self.cfg.redirect_cooldown is not None:
            return self.cfg.redirect_cooldown
        return max(1, math.ceil(self.cadence()))

    def priority(self, track, tracks):
        """UCB1 priority over recency-weighted improvement rate. Higher runs first."""
        if track.round == 0:
            return math.inf
        total_rounds = sum(t.round for t in tracks.values())
        mean = self.rewards.get(track.name, 0.0)
        bonus = self.cfg.explore_weight * math.sqrt(math.log(total_rounds + 1) / (track.round + 1))
        return mean + bonus

    def order(self, ready_tracks, tracks):
        """Order ready tracks by UCB priority, breaking ties deterministically by (round, name)."""
        return sorted(ready_tracks, key=lambda t: (-self.priority(t, tracks), t.round, t.name))

    def should_redirect(self, track, tracks):
        """Whether a stalled track should run a dynamic redirection call before its next worker round."""
        if not self.cfg.directions or track.round == 0 or self.in_speculative(track.name):
            return False
        if self.cfg.max_redirects is not None and self.redirects >= self.cfg.max_redirects:
            return False
        idle = self.idle.get(track.name, 0)
        if idle < self.stall_threshold():
            return False
        last = self.last_redirect.get(track.name)
        if last is not None and track.round - last < self.cooldown_rounds():
            return False
        return True

    def frontier(self, tracks, exclude, limit=None):
        """Top distinct-artifact frontier candidates from other tracks, ordered best-first."""
        cap = limit if limit is not None else max(1, self.cfg.k)
        eligible = [t for name, t in sorted(tracks.items()) if name != exclude and t.best.score is not None]
        ranked = []
        for track in eligible:
            pos = 0
            while pos < len(ranked) and not better(self.metric, track.best.score, ranked[pos].best.score):
                pos += 1
            ranked.insert(pos, track)
        chosen, seen = {}, set()
        for track in ranked:
            if track.best.artifact in seen:
                continue
            seen.add(track.best.artifact)
            chosen[track.name] = track.best
            if len(chosen) >= cap:
                break
        return chosen

    def mark_redirected(self, track):
        """Record a completed or attempted redirection for cooldown and counters."""
        self.redirects += 1
        self.last_redirect[track.name] = track.round
        self.idle[track.name] = 0
        self.since_gain[track.name] = 0
        self.speculative[track.name] = None

    def note_adoption(self, track, improved_best):
        """If an imported candidate becomes the new track best, clear any superseded speculative branch."""
        if improved_best:
            self.speculative[track.name] = None
            self.idle[track.name] = 0
            self.since_gain[track.name] = 0

    def record_attempt(self, track, candidate, parent, reference, local_gain, timed_out=False):
        """Update temporary memory, UCB reward, improvement cadence and speculative grace state."""
        name = track.name
        self.last_attempt[name] = candidate
        reward = normalized_reward(self.metric, parent.score, candidate.score, candidate.status)
        if name in self.rewards:
            decay = self.cfg.reward_decay
            self.rewards[name] = decay * self.rewards[name] + (1.0 - decay) * reward
        else:
            self.rewards[name] = reward

        elapsed = self.since_gain.get(name, 0) + 1
        if local_gain:
            self.intervals.append(elapsed)
            self.since_gain[name] = 0
            self.idle[name] = 0
            self.speculative[name] = None
            return

        self.since_gain[name] = elapsed
        self.idle[name] = self.idle.get(name, 0) + 1

        # Manage speculative rewrite / combine grace windows.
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
            if timed_out or ratio >= self.cfg.speculative_edit_ratio:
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
