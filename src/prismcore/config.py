"""Validated run configuration."""

from dataclasses import asdict, dataclass
from math import isfinite

# Scripted runs spend nothing, so they carry their own values. A live run states its own.
SCRIPTED = dict(
    tokens=10_000,
    reserve=256,
    max_response=128,
    grace=1,
    backoff=0.05,
    outage=2,
    call_failures=3,
    ordered=True,
)
HARNESSES = ("codex", "claude", "cursor")
# A run has nine tracks unless it says otherwise. This is the only named alternative.
PROFILES = {"solo": dict(k=1, depth=0)}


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
    tokens: int | None = None  # The budget. Nothing else ends a run.
    prices: dict | None = None
    explore_weight: float = 1.0
    reward_decay: float = 0.7
    speculative_grace: int = 2
    combine_grace: int = 1
    speculative_edit_ratio: float = 0.15
    worth: float = 4.0
    stall_rounds: int = 2
    optimize_steps: int = 5
    explore_fixes: int = 3
    harness: str = "codex"
    effort: str = "high"
    model: str = "scripted"
    seed: int = 17
    parallel: int | None = None
    evaluation_parallel: int = 1
    reserve: int | None = None
    max_response: int | None = None
    min_samples: int = 3
    grace: float = 0
    backoff: float | None = None
    outage: float | None = None
    call_failures: int | None = None
    ordered: bool = False
    live: bool = False

    def __post_init__(self):
        for name in ("k", "evaluation_parallel", "min_samples", "stall_rounds", "optimize_steps"):
            if not positive(getattr(self, name)):
                raise ValueError(f"{name} must be a positive integer")
        if self.parallel is not None and not positive(self.parallel):
            raise ValueError("parallel must be a positive integer or unset")
        for name in ("tokens", "reserve", "max_response", "call_failures"):
            if not positive(getattr(self, name)):
                raise ValueError(f"{name} must be set to a positive integer")
        for name in ("backoff", "outage"):
            if not positive(getattr(self, name), integer=False):
                raise ValueError(f"{name} must be set to a positive number of seconds")
        if not nonnegative(self.grace, integer=False):
            raise ValueError("grace must be a nonnegative number of seconds")
        for name in ("depth", "seed", "speculative_grace", "combine_grace", "explore_fixes"):
            if not nonnegative(getattr(self, name)):
                raise ValueError(f"{name} must be a nonnegative integer")
        if (self.depth == 0) != (self.k == 1):
            raise ValueError("solo requires K=1 and depth=0, trees require K>=2")
        if (
            self.effort not in ("low", "medium", "high", "xhigh")
            or not isinstance(self.model, str)
            or not self.model.strip()
        ):
            raise ValueError("invalid model or effort")
        if self.harness not in HARNESSES:
            raise ValueError(f"harness must be one of {', '.join(HARNESSES)}")
        if any(type(x) is not bool for x in (self.ordered, self.live)):
            raise ValueError("invalid switch")
        if not nonnegative(self.explore_weight, integer=False):
            raise ValueError("explore_weight must be a nonnegative number")
        if not nonnegative(self.reward_decay, integer=False) or self.reward_decay >= 1:
            raise ValueError("reward_decay must be in [0, 1)")
        if not nonnegative(self.speculative_edit_ratio, integer=False) or self.speculative_edit_ratio > 1:
            raise ValueError("speculative_edit_ratio must be in [0, 1]")
        if not positive(self.worth, integer=False) or self.worth < 1:
            raise ValueError("worth must be a number of at least 1")
        if self.live and self.model == "scripted":
            raise ValueError("live requires an explicit model")
        if self.live and self.ordered:
            raise ValueError("dispatch-order commits are for scripted runs")
        if self.prices is not None:
            if (
                not isinstance(self.prices, dict)
                or set(self.prices) != {"input", "output", "cached_input"}
                or not all(type(v) in (float, int) and isfinite(v) and v >= 0 for v in self.prices.values())
            ):
                raise ValueError("prices require input, cached_input and output per token")

    @classmethod
    def build(cls, profile=None, **settings):
        if profile is not None and profile not in PROFILES:
            raise ValueError("unknown profile")
        defaults = {} if settings.get("live") else SCRIPTED
        return cls(**(defaults | PROFILES.get(profile, {}) | settings))

    def record(self):
        return asdict(self)

    def tracks(self):
        return self.k**self.depth
