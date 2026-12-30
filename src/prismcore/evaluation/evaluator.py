"""The trusted evaluation service and its independent journal."""

import os
import queue
import sys
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict

from prismtrace.capture import Tracer
from prismtrace.serialization import digest

from .scoring import Result, checked, failure


def evaluation_key(identity, split, instances, artifact, repeat):
    return digest([identity, split, instances, artifact, repeat])


@contextmanager
def dedicated(count):
    """Reserve one core per concurrent evaluation and keep the caller's threads off them.

    Yields the reserved cores and a note for the manifest. Where the operating system has no
    affinity interface, or too few cores, nothing is pinned and the note says so.
    """
    if not hasattr(os, "sched_setaffinity"):
        yield None, f"not pinned: {sys.platform} has no CPU affinity interface"
        return
    available = sorted(os.sched_getaffinity(0))
    if len(available) <= count:
        yield None, f"not pinned: {len(available)} cores for {count} concurrent evaluations"
        return
    os.sched_setaffinity(0, available[:-count])
    try:
        yield available[-count:], "dedicated cores"
    finally:
        os.sched_setaffinity(0, available)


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
    """Evaluations run on their own pool, separate from agent calls, one per reserved core."""

    def __init__(self, store, task, scorer, limit, parallel=1, start=0, cores=None, tracer=None):
        self.tracer = tracer or Tracer()
        self.store, self.task, self.scorer, self.limit = store, task, scorer, limit
        self.lock = threading.RLock()
        self.claims, self.results, owners = journal(store)
        self.used = sum(x["charge"] for x in list(self.claims.values())[start:])
        self.cache = {}
        self.tickets = {}
        self.cores = queue.SimpleQueue()
        for core in cores or []:
            self.cores.put(core)
        self.pool = ThreadPoolExecutor(parallel, initializer=self.pin if cores else None)
        # An interrupted external check is charged once and cannot be silently re-run.
        for key, eid in owners.items():
            if eid not in self.results:
                self.finish(
                    eid, failure("infrastructure", self.claims[eid]["count"], "interrupted evaluation")
                )
            future = Future()
            future.set_result(self.results[eid])
            self.cache[key] = future

    def pin(self):
        # A thread's affinity is inherited by the candidate processes it starts.
        os.sched_setaffinity(0, [self.cores.get()])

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
            with self.tracer.scoring(eid):
                result = self.scorer.score(artifact, instances)
            # Only the evaluator's own digest check may report tampering.
            if not (isinstance(result, Result) and result.status == "tampered"):
                result = checked(result, len(instances))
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
