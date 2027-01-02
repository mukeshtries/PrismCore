"""Validated run configuration and named profiles."""

from dataclasses import asdict, dataclass, field
from math import inf, isfinite

# Bounds that may be left unset. Unset is stored as infinity so comparisons need no special case.
BOUNDS = ("rounds", "tokens", "wall", "evaluations")
DAY = 86400  # The reference setting caps a run at 24 hours (paper, Appendix D).
# Scripted runs spend nothing, so they carry their own accounting values. A live run states its own.
SCRIPTED = dict(reserve=256, max_response=128, grace=1, backoff=0.05, outage=2, call_failures=3)
# What one worker round of a live run may use, and whether its saved versions are scored while it works.
LIVE = dict(round_steps=40, call_timeout=900, drafts=True)
# The offline demo is small, and says so here. No other profile has a budget or a round count.
DEMO = dict(rounds=3, tokens=10_000, evaluations=10_000, ordered=True)
ORCHESTRATIONS = ("polyphonic", "fork-flush", "adaptive")
# Who decides on an offer: each track's orchestrator, or one of the paper's two rules without one.
EXCHANGES = ("orchestrator", "score", "combine")
# When tracks exchange: at shares of the token budget, at round counts, or when a round shows the need.
SCHEDULES = ("tokens", "rounds", "progress", "off")
HARNESSES = ("codex", "claude", "cursor")
PROFILES = {
    "reference": dict(wall=DAY),
    "custom": dict(wall=DAY),
    "adaptive": dict(method="adaptive", recon=True, schedule="progress", wall=DAY),
    "solo": dict(k=1, depth=0, schedule="off"),
    "fork-flush": dict(method="fork-flush", k=4, depth=1, directions=False, schedule="off", wall=DAY),
    "offline": DEMO,
}


def positive(value, integer=True):
    kinds = (int,) if integer else (int, float)
    return type(value) in kinds and isfinite(value) and value > 0


def nonnegative(value, integer=True):
    kinds = (int,) if integer else (int, float)
    return type(value) in kinds and isfinite(value) and value >= 0


@dataclass(frozen=True)
class Config:
    k: int = 3
    depth: int = 2
    rounds: int | None = None
    tokens: int | None = None
    wall: int | None = None
    evaluations: int | None = None
    prices: dict | None = None
    cost: float | None = None
    method: str = "polyphonic"
    directions: bool = True
    exchange: str = "orchestrator"
    schedule: str = "tokens"
    levels: dict = field(default_factory=dict)
    recon: bool = False
    explore_weight: float = 1.0
    reward_decay: float = 0.7
    speculative_grace: int = 2
    combine_grace: int = 1
    speculative_edit_ratio: float = 0.15
    worth: float = 4.0
    stall_rounds: int = 2
    max_redirects: int | None = None
    harness: str = "codex"
    effort: str = "high"
    model: str = "scripted"
    seed: int = 17
    parallel: int | None = None
    evaluation_parallel: int = 1
    reserve: int | None = None
    max_response: int | None = None
    min_samples: int = 3
    call_timeout: float | None = None  # Seconds that one try of any agent call may take.
    round_steps: int | None = None  # Commands and file edits that one try of a worker may make.
    patience: float | None = None  # Seconds a worker may go on without a better version.
    drafts: bool = False  # Score the versions a worker saves during its round, and keep the best.
    grace: float = 0
    backoff: float | None = None
    outage: float | None = None
    call_failures: int | None = None
    hard: bool = False
    ordered: bool = False
    profile_name: str = "offline"
    live: bool = False

    def __post_init__(self):
        for name in BOUNDS:
            value = getattr(self, name)
            if value is None or value == inf:
                object.__setattr__(self, name, inf)
            elif not positive(value):
                raise ValueError(f"{name} must be a positive integer or unset")
        for name in ("k", "evaluation_parallel", "min_samples"):
            if not positive(getattr(self, name)):
                raise ValueError(f"{name} must be a positive integer")
        if self.parallel is not None and not positive(self.parallel):
            raise ValueError("parallel must be a positive integer or unset")
        for name in ("reserve", "max_response"):
            if not positive(getattr(self, name)):
                raise ValueError(f"{name} must be set to a positive integer")
        for name in ("call_timeout", "patience"):
            if getattr(self, name) is not None and not positive(getattr(self, name), integer=False):
                raise ValueError(f"{name} must be positive or unset")
        if self.round_steps is not None and not positive(self.round_steps):
            raise ValueError("round_steps must be a positive integer or unset")
        for name in ("backoff", "outage"):
            if not positive(getattr(self, name), integer=False):
                raise ValueError(f"{name} must be set to a positive number of seconds")
        if not positive(self.call_failures):
            raise ValueError("call_failures must be set to a positive integer")
        if type(self.grace) not in (int, float) or not isfinite(self.grace) or self.grace < 0:
            raise ValueError("grace must be a nonnegative number of seconds")
        for name in ("depth", "seed"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 0:
                raise ValueError(f"{name} must be a nonnegative integer")
        if (self.depth == 0) != (self.k == 1):
            raise ValueError("solo requires K=1 and depth=0, trees require K>=2")
        if self.schedule not in SCHEDULES:
            raise ValueError(f"schedule must be one of {', '.join(SCHEDULES)}")
        if (
            self.effort not in ("low", "medium", "high", "xhigh")
            or not isinstance(self.model, str)
            or not self.model.strip()
        ):
            raise ValueError("invalid model or effort")
        if any(
            type(x) is not bool
            for x in (self.hard, self.ordered, self.live, self.directions, self.recon, self.drafts)
        ):
            raise ValueError("invalid switch")
        if not nonnegative(self.explore_weight, integer=False):
            raise ValueError("explore_weight must be a nonnegative number")
        if not (
            type(self.reward_decay) in (int, float)
            and isfinite(self.reward_decay)
            and 0 <= self.reward_decay < 1
        ):
            raise ValueError("reward_decay must be in [0, 1)")
        for name in ("speculative_grace", "combine_grace"):
            if not nonnegative(getattr(self, name)):
                raise ValueError(f"{name} must be a nonnegative integer")
        if not (
            type(self.speculative_edit_ratio) in (int, float)
            and isfinite(self.speculative_edit_ratio)
            and 0 <= self.speculative_edit_ratio <= 1
        ):
            raise ValueError("speculative_edit_ratio must be in [0, 1]")
        if not positive(self.worth, integer=False) or self.worth < 1:
            raise ValueError("worth must be a number of at least 1")
        if not positive(self.stall_rounds):
            raise ValueError("stall_rounds must be a positive integer")
        if self.max_redirects is not None and not nonnegative(self.max_redirects):
            raise ValueError("max_redirects must be a nonnegative integer or unset")
        for name, known in (("method", ORCHESTRATIONS), ("exchange", EXCHANGES), ("harness", HARNESSES)):
            if getattr(self, name) not in known:
                raise ValueError(f"{name} must be one of {', '.join(known)}")
        if self.method == "adaptive" and self.schedule not in ("progress", "off"):
            raise ValueError("the adaptive method exchanges on progress. Set schedule to progress or off")
        if self.method != "adaptive" and self.schedule == "progress":
            raise ValueError("only the adaptive method has the progress schedule")
        if self.profile_name not in PROFILES:
            raise ValueError("unknown profile")
        if self.profile_name == "reference" and (
            (self.k, self.depth, self.effort) != (3, 2, "high")
            or self.wall > DAY
            or (self.method, self.directions, self.exchange, self.recon)
            != ("polyphonic", True, "orchestrator", False)
        ):
            raise ValueError(
                "reference requires K=3 depth=2, high effort, directions, orchestrator decisions and "
                "at most 24 hours. Use the custom profile for anything else"
            )
        if self.method == "fork-flush" and (
            (self.depth, self.directions, self.schedule, self.rounds) != (1, False, "off", inf)
            or self.tokens == inf
        ):
            raise ValueError("fork-flush needs depth=1, no directions, schedule off, tokens and no rounds")
        if self.profile_name == "solo" and self.depth:
            raise ValueError("solo requires a single track")
        if self.live and (self.profile_name == "offline" or self.model == "scripted"):
            raise ValueError("live requires a profile other than offline and an explicit model")
        if self.live and self.ordered:
            raise ValueError("dispatch-order commits are for scripted runs")
        if self.drafts and self.ordered:
            raise ValueError(
                "drafts are scored as they appear, so they cannot be committed in dispatch order"
            )
        if self.patience is not None and not self.drafts:
            raise ValueError("patience needs drafts, because only their scores show a better version")
        if not isinstance(self.levels, dict):
            raise ValueError("levels must be a mapping")
        levels = {int(k): v for k, v in self.levels.items()}
        if levels and self.schedule == "progress":
            raise ValueError("the progress schedule has no levels")
        if (
            self.depth > 2
            and self.schedule != "progress"
            and any(n not in levels for n in range(3, self.depth + 1))
        ):
            raise ValueError("explicit schedules required above depth two")
        for level, times in levels.items():
            if (
                not 1 <= level <= self.depth
                or not isinstance(times, list)
                or any(
                    type(t) is not int or t <= 0 or (self.schedule == "tokens" and t >= 100) for t in times
                )
                or len(set(times)) != len(times)
            ):
                raise ValueError("invalid schedule levels or milestones")
        object.__setattr__(self, "levels", levels)
        if self.prices is not None:
            if (
                not isinstance(self.prices, dict)
                or set(self.prices) != {"input", "output", "cached_input"}
                or not all(type(v) in (float, int) and isfinite(v) and v >= 0 for v in self.prices.values())
            ):
                raise ValueError("prices require input, cached_input and output per token")
        if self.cost is not None and (not self.prices or not positive(self.cost, integer=False)):
            raise ValueError("positive cost limit requires prices")
        # A cached evaluation is free, so an evaluation limit alone cannot end a run.
        if self.cost is None and all(getattr(self, name) == inf for name in ("tokens", "wall", "rounds")):
            raise ValueError("set at least one finite bound: tokens, wall, cost or rounds")
        if self.depth and self.schedule == "tokens" and self.tokens == inf:
            raise ValueError("the token schedule requires a token budget")
        if self.schedule == "rounds" and self.rounds == inf:
            raise ValueError("the round schedule requires a finite round count")

    @classmethod
    def profile(cls, name, **overrides):
        if name not in PROFILES:
            raise ValueError("unknown profile")
        defaults = LIVE if overrides.get("live") else SCRIPTED
        return cls(profile_name=name, **(defaults | PROFILES[name] | overrides))

    def record(self):
        """The serializable form. An unset bound is null."""
        data = asdict(self)
        for name in BOUNDS:
            if data[name] == inf:
                data[name] = None
        return data

    def tracks(self):
        return self.k**self.depth

    def milestones(self):
        if self.schedule in ("off", "progress") or not self.depth:
            return {}
        defaults = {1: list(range(10, 100, 10)), 2: [25, 50, 75]}
        if self.schedule == "rounds":
            defaults = {1: list(range(4, self.rounds, 4)), 2: list(range(8, self.rounds, 8))}
        by_time = {}
        for level in range(1, self.depth + 1):
            for time in self.levels.get(level, defaults.get(level, [])):
                if self.schedule == "rounds" and time >= self.rounds:
                    continue
                by_time.setdefault(time, []).append(level)
        return dict(sorted(by_time.items()))
