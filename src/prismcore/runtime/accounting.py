"""Shared model budget. Reservations affect admission only."""

from decimal import Decimal
from math import ceil, isfinite
from threading import RLock


class Budget:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = RLock()
        self.active = set()
        self.calls = self.tokens = self.reported = self.simulated = self.estimated = 0
        self._cost = Decimal(0)
        self.samples = {}
        self.elapsed = 0

    @property
    def reserved(self):
        return len(self.active) * self.cfg.reserve

    @property
    def cost(self):
        return float(self._cost) if self.cfg.prices else None

    @property
    def stop(self):
        if self.tokens >= self.cfg.tokens:
            return "tokens"
        if self.elapsed >= self.cfg.wall:
            return "wall"
        if self.cfg.cost is not None and self._cost >= Decimal(str(self.cfg.cost)):
            return "cost"
        return None

    def can_admit(self, key):
        with self.lock:
            if key in self.active or self.stop:
                return False
            if self.active:
                needed = self.reserved + self.cfg.reserve
                if self.tokens + needed > self.cfg.tokens:
                    return False
                if (
                    self.cfg.cost is not None
                    and self.cost + needed * max(self.cfg.prices.values()) > self.cfg.cost
                ):
                    return False
            return True

    def admit(self, key):
        with self.lock:
            if not self.can_admit(key):
                return False
            self.active.add(key)
            return True

    def charge(self, role, turns, duration, *, key=None, refused=False, simulated=True):
        with self.lock:
            if key is not None:
                self.active.remove(key)
            if not isfinite(duration) or duration < 0:
                raise ValueError("invalid call duration")
            self.calls += 1
            samples = self.samples.setdefault(role, [])
            reported = estimated = 0
            cached_total = reasoning_total = 0
            inputs = outputs = 0
            cost = Decimal(0)
            prices = {k: Decimal(str(v)) for k, v in (self.cfg.prices or {}).items()}
            ceiling = max(prices.values(), default=Decimal(0))
            for raw in turns or ([] if refused else [{}]):

                def count(field):
                    value = raw.get(field) if isinstance(raw, dict) else None
                    return value if type(value) is int and value >= 0 else None

                if count("input") == 0:
                    # Every call sends a prompt. A turn that counts no input tokens reported no usage.
                    raw = {}
                inp, out = count("input"), count("output")
                cache, reasoning = count("cached_input_subset") or 0, count("reasoning_subset") or 0
                if inp is not None and out is not None and cache <= inp and reasoning <= out:
                    reported += inp + out
                    inputs += inp - cache
                    outputs += out
                    cached_total += cache
                    reasoning_total += reasoning
                    if prices:
                        cost += (
                            (inp - cache) * prices["input"]
                            + cache * prices["cached_input"]
                            + out * prices["output"]
                        )
                else:
                    known = max(inp or 0, cache) + max(out or 0, reasoning)
                    estimate = (
                        known + self.cfg.max_response
                        if known or inp is not None or out is not None
                        else (max((n for n, _ in samples), default=self.cfg.reserve))
                    )
                    if len(samples) >= self.cfg.min_samples and duration > 0:
                        rate = max(n / seconds for n, seconds in samples)
                        estimate = max(known, min(estimate, ceil(2 * rate * duration)))
                    estimated += estimate
                    if prices and prices["input"] == ceiling:
                        inputs += estimate
                    else:
                        outputs += estimate
                    cost += estimate * ceiling
            total = reported + estimated
            if not estimated and not refused and duration > 0:
                samples.append((total, duration))
            self.tokens += total
            self.estimated += estimated
            if simulated:
                self.simulated += reported
            else:
                self.reported += reported
            self._cost += cost
            return dict(
                tokens=total,
                turns=len(turns),
                reported=0 if simulated else reported,
                cached_input_subset=cached_total,
                reasoning_subset=reasoning_total,
                input=inputs,
                output=outputs,
                cached_input=cached_total,
                simulated=reported if simulated else 0,
                estimated=estimated,
                cost=float(cost) if prices else None,
                cumulative=self.tokens,
                overrun=max(0, self.tokens - self.cfg.tokens),
                min_samples=self.cfg.min_samples,
            )
