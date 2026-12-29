"""Data-only tasks and the trusted evaluation service."""

import inspect
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from math import isfinite

from .storage import digest
from .worker import encode, parse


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


def evaluation_key(identity, split, instances, artifact, repeat):
    return digest([identity, split, instances, artifact, repeat])


def journal(store):
    """Replay the independent evaluator journal, including outstanding claims."""
    claims, results, owners = {}, {}, {}
    for op, data in store.read("journal"):
        eid = data["id"]
        if op == "submit":
            if eid in claims:
                raise ValueError("duplicate evaluation ID")
            claims[eid] = data
            key = data["key"]
            if data["hit"] != (key in owners) or (data["hit"] and data["charge"]):
                raise ValueError("inconsistent cache ledger")
            if data["charge"]:
                owners[key] = eid
        elif op == "result":
            if eid not in claims or eid in results:
                raise ValueError("inconsistent evaluation result")
            claim = claims[eid]
            result = store.get(data["result"])
            if claim["hit"]:
                owner = owners[claim["key"]]
                if owner not in results or results[owner]["result"] != result:
                    raise ValueError("cache result mismatch")
            results[eid] = dict(claim, result=result, artifact=store.get(claim["blob"]))
        else:
            raise ValueError("invalid journal operation")
    return claims, results, owners


class Evaluator:
    def __init__(self, store, task, scorer, limit, parallel=4, start=0):
        self.store, self.task, self.scorer, self.limit = store, task, scorer, limit
        self.lock = threading.RLock()
        self.claims, self.results, owners = journal(store)
        self.used = sum(x["charge"] for x in list(self.claims.values())[start:])
        self.cache = {}
        self.tickets = {}
        self.pool = ThreadPoolExecutor(parallel)
        # An interrupted external check is charged once and cannot be silently re-run.
        for key, eid in owners.items():
            if eid not in self.results:
                self.finish(
                    eid, failure("infrastructure", self.claims[eid]["count"], "interrupted evaluation")
                )
            future = Future()
            future.set_result(self.results[eid])
            self.cache[key] = future

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.pool.shutdown()

    def finish(self, eid, result):
        with self.lock:
            data = asdict(result)
            self.store.append("result", dict(id=eid, result=self.store.put(data)), "journal")
            claim = self.claims[eid]
            self.results[eid] = dict(claim, result=data, artifact=self.store.get(claim["blob"]))
            return self.results[eid]

    def evaluate(self, eid, artifact, instances):
        try:
            result = checked(self.scorer.score(artifact, instances), len(instances))
        except Exception as exc:
            result = failure("infrastructure", len(instances), str(exc))
        return self.finish(eid, result)

    def submit(self, eid, artifact, split="training", instances=None, repeat=None):
        instances = self.task.instances(split) if instances is None else instances
        if not instances:
            raise ValueError("empty instances")
        key = evaluation_key(self.scorer.identity, split, instances, artifact, repeat)
        with self.lock:
            if eid in self.claims:
                if self.claims[eid]["key"] != key:
                    raise ValueError("evaluation ID reused")
                if eid in self.tickets:
                    return self.tickets[eid]
                if eid in self.results:
                    future = Future()
                    future.set_result(self.results[eid])
                    return future
            else:
                hit = key in self.cache
                count = len(instances)
                charge = count if not hit and self.used + count <= self.limit else 0
                claim = dict(
                    id=eid,
                    key=key,
                    split=split,
                    blob=self.store.put(artifact),
                    hit=hit,
                    charge=charge,
                    count=count,
                    repeat=repeat,
                    identity=self.scorer.identity,
                )
                self.store.append("submit", claim, "journal")
                self.claims[eid] = claim
                self.used += charge
            claim = self.claims[eid]
            if claim["hit"]:
                owner = self.cache[key]
                future = self.pool.submit(lambda: self.finish(eid, Result(**owner.result()["result"])))
            elif claim["charge"]:
                future = self.pool.submit(self.evaluate, eid, artifact, instances)
                self.cache[key] = future
            else:
                future = Future()
                future.set_result(
                    self.finish(eid, failure("infrastructure", len(instances), "evaluation budget"))
                )
            self.tickets[eid] = future
            return future
