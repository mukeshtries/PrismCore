"""Data-only task definitions."""

from dataclasses import asdict, dataclass, field

from ..serialization import encode


@dataclass(frozen=True)
class Task:
    public: str
    initial: str
    metric: str
    training: list
    heldout: list = field(default_factory=list)
    repeats: int = 1

    def __post_init__(self):
        if (
            self.metric not in ("min", "max")
            or not isinstance(self.public, str)
            or not self.public.strip()
            or not isinstance(self.initial, str)
            or len(self.initial.encode()) > 65536
            or not isinstance(self.training, list)
            or not self.training
            or not isinstance(self.heldout, list)
            or type(self.repeats) is not int
            or not 1 <= self.repeats <= 100
        ):
            raise ValueError("invalid task")
        encode(asdict(self))

    def instances(self, split):
        if split == "training":
            return self.training
        if split == "heldout" and self.heldout:
            return self.heldout
        raise ValueError("unknown or empty split")


def demo():
    return Task(
        "Submit a JSON array of three integers in [-99,99]. Minimize mean L1 distance to the training targets using the per-coordinate errors.",
        "[0,0,0]",
        "min",
        [[6, 4, 2], [4, 6, 2], [5, 5, 3]],
        [[5, 4, 2]],
    )
