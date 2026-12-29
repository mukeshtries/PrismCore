"""Evaluation results, their validation and the built-in scorer."""

import inspect
from dataclasses import asdict, dataclass
from math import isfinite

from ..serialization import digest, encode, parse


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
    """The mean of per-instance L1 distances, negated for maximization."""

    def __init__(self, task):
        self.task = task
        self.identity = digest(inspect.getsource(type(self)))
        self.width = len(task.training[0]) if isinstance(task.training[0], list) else 0
        if not 1 <= self.width <= 128 or not all(self.valid(x) for x in task.training + task.heldout):
            raise ValueError("expected equal-sized integer targets in [-99,99]")

    def valid(self, values):
        return (
            isinstance(values, list)
            and len(values) == self.width
            and all(type(x) is int and -99 <= x <= 99 for x in values)
        )

    def score(self, artifact, instances):
        try:
            data = parse(artifact) if len(artifact.encode()) <= 65536 else None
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
    if (
        not isinstance(result, Result)
        or not isinstance(result.feedback, list)
        or len(result.feedback) != count
    ):
        return failure("invalid_score", count)
    if result.status not in (
        "ok",
        "wrong_answer",
        "timeout",
        "crash",
        "invalid_output",
        "infrastructure",
        "isolation",
    ):
        return failure("invalid_score", count)
    if result.status == "ok" and not valid_number(result.score):
        return failure("invalid_score", count)
    if result.status != "ok" and result.score is not None:
        return failure("invalid_score", count)
    for row in result.feedback:
        if not isinstance(row, dict) or set(row) != {"status", "score", "feedback"}:
            return failure("invalid_score", count)
        if row["status"] == "ok":
            if not valid_number(row["score"]):
                return failure("invalid_score", count)
        elif result.status == "ok" or row["score"] is not None:
            return failure("invalid_score", count)
    try:
        encode(asdict(result))
    except (ValueError, TypeError, RecursionError):
        return failure("invalid_score", count)
    return result
