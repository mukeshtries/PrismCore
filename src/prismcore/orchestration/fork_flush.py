"""Fork-and-Flush (Cai et al. 2026, arXiv 2610.07447), the paper's multi-agent control.

K branches explore from the same state. The best one continues alone until the next fork, when its
state is copied to all K branches and the others' work is discarded. Every worker call is a fresh
agent, so the chat context is always flushed.
"""

from .search import better

# Percent of the token budget. The first round of branches opens the run.
FORKS = (33, 66)
EXPLORE = 6  # What each branch may spend before the best one is chosen.


class ForkFlush:
    offset = 0

    def __init__(self, tokens, metric):
        self.tokens, self.metric = tokens, metric
        self.times = FORKS
        self.consumed = set()
        self.leader = None  # None while the branches explore.

    def runs(self, track):
        """Whether this track may start another round now."""
        if self.leader is None:
            return track.spent * 100 < EXPLORE * self.tokens
        return track.name == self.leader

    def cross(self, tokens, tracks):
        # A branch in flight could still change which one is best.
        if not tracks or tokens >= self.tokens or any(t.busy for t in tracks.values()):
            return []
        if self.leader is None:
            if any(self.runs(t) for t in tracks.values()):
                return []
            best = None
            for name in sorted(tracks):
                if best is None or better(self.metric, tracks[name].best.score, tracks[best].best.score):
                    best = name
            self.leader = best
            return [dict(time=tokens * 100 // self.tokens, batches={}, leader=best)]
        due = [
            time for time in self.times if time not in self.consumed and tokens * 100 >= time * self.tokens
        ]
        if not due:
            return []
        self.consumed.update(due)
        source, self.leader = tracks[self.leader], None
        for track in tracks.values():
            track.history, track.best, track.spent = list(source.history), source.best, 0
        return [dict(time=due[-1], batches={}, forked=source.name)]
