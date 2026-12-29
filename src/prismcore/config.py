"""Validated run configuration and named profiles."""

from dataclasses import dataclass, field
from math import isfinite


@dataclass(frozen=True)
class Config:
    k: int = 3
    depth: int = 2
    rounds: int = 3
    tokens: int = 10_000
    schedule: str = "tokens"
    levels: dict = field(default_factory=dict)
    history: int = 6
    effort: str = "high"
    model: str = "scripted"
    seed: int = 17
    parallel: int = 9
    wall: int = 86400
    evaluations: int = 10_000
    reserve: int = 256
    max_response: int = 128
    min_samples: int = 3
    assignment_tokens: int = 4096
    context_bytes: int = 65536
    hard: bool = False
    prices: dict | None = None
    cost: float | None = None
    ordered: bool = True
    profile_name: str = "offline"
    live: bool = False

    def __post_init__(self):
        for name in (
            "k",
            "rounds",
            "tokens",
            "parallel",
            "wall",
            "evaluations",
            "reserve",
            "max_response",
            "min_samples",
            "assignment_tokens",
            "context_bytes",
        ):
            if type(getattr(self, name)) is not int or getattr(self, name) < 1:
                raise ValueError(f"{name} must be a positive integer")
        for name in ("history", "depth", "seed"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 0:
                raise ValueError(f"{name} must be a nonnegative integer")
        if self.k > 64 or self.depth > 8 or self.k**self.depth > 256 or self.parallel > 256:
            raise ValueError("maximum 256 tracks and threads, K <= 64 and depth <= 8")
        if (self.depth == 0) != (self.k == 1):
            raise ValueError("solo requires K=1 and depth=0, trees require K>=2")
        if self.wall > 86400 or self.schedule not in ("tokens", "rounds", "off"):
            raise ValueError("wall <= 86400 and schedule tokens, rounds or off required")
        if (
            self.effort not in ("low", "medium", "high", "xhigh")
            or not isinstance(self.model, str)
            or not self.model.strip()
        ):
            raise ValueError("invalid model or effort")
        if any(type(x) is not bool for x in (self.hard, self.ordered, self.live)):
            raise ValueError("invalid switch")
        if self.profile_name not in ("reference", "solo", "lean", "offline"):
            raise ValueError("unknown profile")
        if self.profile_name == "reference" and (self.k, self.depth, self.effort) != (3, 2, "high"):
            raise ValueError("reference requires K=3 depth=2 and high effort")
        if self.profile_name == "lean" and (self.k, self.depth) != (2, 2):
            raise ValueError("lean requires K=2 depth=2")
        if self.profile_name == "solo" and self.depth:
            raise ValueError("solo requires a single track")
        if self.live and (self.profile_name == "offline" or self.model == "scripted"):
            raise ValueError("live requires a named profile and explicit model")
        if not isinstance(self.levels, dict):
            raise ValueError("levels must be a mapping")
        levels = {int(k): v for k, v in self.levels.items()}
        if self.depth > 2 and any(n not in levels for n in range(3, self.depth + 1)):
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
        if self.cost is not None and (
            not self.prices
            or type(self.cost) not in (float, int)
            or not isfinite(self.cost)
            or self.cost <= 0
        ):
            raise ValueError("positive cost limit requires prices")

    @classmethod
    def profile(cls, name, **overrides):
        settings = {
            "reference": {},
            "offline": {},
            "solo": dict(k=1, depth=0, schedule="off"),
            "lean": dict(k=2, depth=2, history=2),
        }
        if name not in settings:
            raise ValueError("unknown profile")
        return cls(profile_name=name, **(settings[name] | overrides))

    def milestones(self):
        if self.schedule == "off" or not self.depth:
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
