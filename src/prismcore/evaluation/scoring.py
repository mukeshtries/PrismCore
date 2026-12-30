"""Evaluation results, their validation and the demo scorer."""

import inspect
from dataclasses import asdict, dataclass
from math import isfinite

from prismtrace.serialization import digest, encode, parse

# The shared status vocabulary (paper A.2). "tampered" and "invalid_score" are set by the runtime only.
STATUSES = ("ok", "wrong_answer", "timeout", "memory", "crash", "invalid_output", "infrastructure")


@dataclass(frozen=True)
class Result:
    status: str
    score: float | None
    feedback: list
    diagnostic: str = ""


def failure(status, count, detail=""):
    return Result(
        status, None, [dict(status=status, score=None, feedback=status) for _ in range(count)], detail
    )


class Scorer:
    """The demo scorer: the mean of per-instance L1 distances, negated for maximization."""

    def __init__(self, task):
        self.task = task
        self.identity = digest(inspect.getsource(type(self)))
        self.width = len(task.training[0]) if isinstance(task.training[0], list) else 0
        if not self.width or not all(self.valid(x) for x in task.training + task.heldout):
            raise ValueError("expected equal-sized integer targets in [-99,99]")

    def valid(self, values):
        return (
            isinstance(values, list)
            and len(values) == self.width
            and all(type(x) is int and -99 <= x <= 99 for x in values)
        )

    def score(self, artifact, instances):
        try:
            data = parse(artifact)
        except (ValueError, RecursionError):
            data = None
        if not self.valid(data):
            return failure("wrong_answer", len(instances))
        rows = []
        for target in instances:
            errors = [b - a for a, b in zip(data, target, strict=True)]
            value = sum(map(abs, errors))
            rows.append(
                dict(
                    status="ok",
                    score=value if self.task.metric == "min" else -value,
                    feedback={"errors": errors},
                )
            )
        return Result("ok", sum(r["score"] for r in rows) / len(rows), rows)


def valid_number(value):
    return type(value) in (float, int) and isfinite(value)


def checked(result, count):
    """Accept any structurally valid result. The aggregate and its penalties are the task's own rule."""
    if (
        not isinstance(result, Result)
        or not isinstance(result.feedback, list)
        or len(result.feedback) != count
        or result.status not in STATUSES
        or not (valid_number(result.score) or (result.score is None and result.status != "ok"))
    ):
        return failure("invalid_score", count)
    for row in result.feedback:
        if (
            not isinstance(row, dict)
            or set(row) != {"status", "score", "feedback"}
            or row["status"] not in STATUSES
            or not (valid_number(row["score"]) or (row["score"] is None and row["status"] != "ok"))
        ):
            return failure("invalid_score", count)
    try:
        encode(asdict(result))
    except (ValueError, TypeError, RecursionError):
        return failure("invalid_score", count)
    return result
