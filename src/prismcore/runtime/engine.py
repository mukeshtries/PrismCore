"""Concurrent dispatch, durable transitions, recovery and read-only audit."""

import queue
import shutil
import sys
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, wait
from copy import deepcopy
from dataclasses import asdict
from importlib.resources import files
from pathlib import Path

from ..config import Config
from ..evaluation.evaluator import Evaluator, dedicated, journal
from ..evaluation.scoring import Scorer
from ..orchestration.planning import preview
from ..providers.base import INFRA, Reply, fault_of
from ..providers.scripted import Scripted
from ..serialization import digest, encode, parse
from ..storage import Store
from ..workers.worker import TEMPLATES
from .state import State

# Sources whose contents identify the search method. A run replays only against matching digests.
# A changed "runtime" entry can be approved explicitly when resuming.
METHODS = {
    "config": "config.py",
    "process": "process.py",
    "serialization": "serialization.py",
    "storage": "storage.py",
    "search": "orchestration/search.py",
    "planning": "orchestration/planning.py",
    "protocol": "workers/protocol.py",
    "worker": "workers/worker.py",
    "provider": "providers/base.py",
    "scripted": "providers/scripted.py",
    "codex": "providers/codex.py",
    "task": "evaluation/task.py",
    "scoring": "evaluation/scoring.py",
    "evaluator": "evaluation/evaluator.py",
    "external": "evaluation/external.py",
    "sandbox": "evaluation/sandbox.py",
    "accounting": "runtime/accounting.py",
    "access": "runtime/access.py",
    "state": "runtime/state.py",
    "runtime": "runtime/engine.py",
}


def identity():
    package = files("prismcore")
    return dict(
        environment=[sys.platform, sys.implementation.name, list(sys.version_info[:3])],
        methods={name: digest((package / path).read_text()) for name, path in METHODS.items()},
        prompts=digest(TEMPLATES),
    )


def transition(state, op, args, results=None):
    if op == "settle":
        if results is None or args["eid"] not in results:
            raise ValueError("missing evaluator journal entry")
        entry = results[args["eid"]]
        if digest(entry) != args["entry"]:
            raise ValueError("evaluation ledger mismatch")
        return state.settle(args["eid"], entry)
    if op == "reply":
        args = dict(args, response=state.store.get(args["response"]))
    if op in ("start", "reply", "operation", "boundary", "reconfigure"):
        return getattr(state, op)(**args)
    raise ValueError(f"unrecognized event {op}")


def replay(store, *, incomplete=False, worker=None, approve=None):
    rows = store.read()
    if not rows or rows[0][0] != "manifest":
        raise ValueError("missing manifest")
    header = rows[0][1]
    recorded, current = deepcopy(header["identity"]), deepcopy(identity())
    recorded["methods"].pop("runtime")
    runtime = current["methods"].pop("runtime")
    if recorded != current:
        raise ValueError("incompatible environment or search methods")
    state = State(store, header, worker, replay=True)
    claims, results, _ = journal(store)
    for seq, (op, row) in enumerate(rows[1:], 2):
        if state.stop and op != "reconfigure":
            raise ValueError("event after boundary")
        effect = transition(state, op, row["args"], results)
        if encode(effect) != encode(row["effect"]):
            raise ValueError(f"replay mismatch at sequence {seq}")
    outstanding = set(claims) - state.evaluations.keys()
    if incomplete and not state.stop:
        allowed = set(state.pending)
        if not state.tracks:
            allowed.add("initial")
        if state.best:
            allowed.add(f"final-{state.segment}-{len(state.final)}")
        if not outstanding <= allowed:
            raise ValueError("unrelated evaluator journal entry")
    elif outstanding or state.active or state.pending or not state.stop:
        raise ValueError("incomplete wake or inconsistent evaluation ledger")
    elif state.held and state.stop != "paused":
        raise ValueError("incomplete wake or inconsistent evaluation ledger")
    if state.tampered:
        raise ValueError("the evaluator changed during the run")
    if state.runtime != runtime and not (incomplete and state.stop == "paused" and approve):
        raise ValueError("runtime change requires explicit approval")
    return state


def audit(path):
    store = Store(path)
    with store.lock(shared=True):
        state = replay(store)
        for path in store.blobs.iterdir():
            store.get(path.name)
        report = state.report()
        if parse((store.path / "report.json").read_text()) != report:
            raise ValueError("report mismatch")
        if report["winner"] and (store.path / "winner.txt").read_text() != report["winner"]["artifact"]:
            raise ValueError("winner mismatch")
        return report


def pause(path):
    store = Store(path)
    try:
        with store.lock(shared=True):
            raise ValueError("no active run")
    except ValueError as exc:
        if str(exc) != "run is active":
            raise
    (store.path / "pause").touch(mode=0o600)


def fork(path, destination, **changes):
    parent = Store(path)
    if Path(destination).resolve().is_relative_to(parent.path):
        raise ValueError("fork must be outside the parent")
    with parent.lock(shared=True):
        state = replay(parent)
        if state.held or any(t.busy or t.pair for t in state.tracks.values()):
            raise ValueError("unconsumed assignment or pairing")
        cfg = Config(**(state.cfg.record() | changes))
        args = dict(config=cfg.record(), approval="fork", fork=True)
        effect = state.reconfigure(**args)
        child = Store(destination, create=True)
        for name in ("events", "journal"):
            shutil.copyfile(parent.path / name, child.path / name)
        shutil.copytree(parent.blobs, child.blobs, dirs_exist_ok=True)
        child.append("reconfigure", dict(args=args, effect=effect))
        child.append(
            "boundary", dict(args=dict(reason="paused", elapsed=0), effect=state.boundary("paused", 0))
        )
        save_report(child, state.report())
        return state.report()


def save_report(store, report):
    for name, data in [
        ("report.json", encode(report) + "\n"),
        ("winner.txt", report["winner"]["artifact"] if report["winner"] else None),
    ]:
        if data is not None:
            tmp = store.path / (name + ".tmp")
            tmp.write_text(data)
            tmp.replace(store.path / name)
        elif name == "winner.txt":
            (store.path / name).unlink(missing_ok=True)


class Run:
    def __init__(
        self,
        path,
        config,
        task,
        provider=None,
        *,
        scorer=None,
        worker=None,
        clock=None,
        pause_when=None,
        resume=False,
        approve=None,
    ):
        self.store = Store(path, create=not resume)
        self.cfg, self.task = config, task
        self.provider = provider or Scripted(config.seed)
        self.scorer = scorer or Scorer(task)
        self.worker = worker
        self.clock = clock or (time.monotonic if config.live else None)
        self.pause_when = pause_when
        self.resuming = resume
        self.approve = approve
        self.mutex = threading.RLock()
        self.cancellations = {}
        self.started = {}
        self.pause_time = None
        self.paused = False
        self.jobs = {}
        self.finished = queue.SimpleQueue()
        self.state = None
        self.outage_from = None
        self.attempts = {}
        self.final_stop = False
        self.recovering = False
        self.stopped = set()

    @classmethod
    def resume(cls, path, *, config=None, task=None, **kwargs):
        store = Store(path)
        with store.lock(shared=True):
            state = replay(store, incomplete=True, worker=kwargs.get("worker"), approve=kwargs.get("approve"))
        return cls(path, config or state.cfg, task or state.task, resume=True, **kwargs)

    def event(self, kind, **args):
        with self.mutex:
            if kind == "reply":
                args["response"] = self.store.put(args["response"])
            effect = transition(self.state, kind, args, self.evaluator.results if kind == "settle" else None)
            self.store.append(kind, dict(args=args, effect=effect))
            if self.pause_when and self.pause_when(self.state):
                self.paused = True
            return effect

    def operation(self, actor, op, target, message=""):
        with self.mutex:
            wake = next((k for k, (r, *_) in self.state.active.items() if r.actor == actor), None)
            result = self.event("operation", actor=actor, op=op, target=target, message=message, wake=wake)
            if result["allowed"] and op == "stop":
                self.stopped.add(wake)
                self.cancellations[wake].set()
            return result["allowed"]

    def open(self):
        if self.cfg.live == self.provider.simulated:
            raise ValueError("provider mode mismatch")
        if self.cfg.live and not self.provider.ready:
            self.provider.preflight()
        if self.resuming:
            state = replay(self.store, incomplete=True, worker=self.worker, approve=self.approve)
            state.replay = False
            if state.finished:
                raise ValueError("run already finished")
            if state.header["evaluator"] != self.scorer.identity or state.task != self.task:
                raise ValueError("incompatible evaluator or task")
            if not state.stop and (state.cfg != self.cfg or state.provider != self.provider.identity):
                raise ValueError("recover incomplete run before changing settings")
            self.state = state
            if state.stop:
                self.event(
                    "reconfigure",
                    config=self.cfg.record(),
                    approval=self.approve,
                    fork=False,
                    provider=self.provider.identity,
                    runtime=identity()["methods"]["runtime"],
                )
        else:
            header = dict(
                run_id=uuid.uuid4().hex,
                config=self.cfg.record(),
                task=asdict(self.task),
                identity=identity(),
                provider=self.provider.identity,
                evaluator=self.scorer.identity,
                preview=preview(self.cfg),
                evaluation=dict(
                    parallel=self.cfg.evaluation_parallel, cores=self.cores, pinning=self.pinning
                ),
                commits="dispatch order" if self.cfg.ordered else "completion order",
            )
            self.store.append("manifest", header)
            self.state = State(self.store, header, self.worker)

    def elapsed(self, duration=0):
        if self.clock:
            return max(self.state.budget.elapsed, self.clock() - self.start_time)
        return self.state.budget.elapsed + duration

    def poll(self):
        if (self.store.path / "pause").exists():
            self.paused = True
        now = time.monotonic()
        # An agent call has no time limit of its own. It ends with the run's wall time.
        spent = bool(self.clock) and self.elapsed() >= self.cfg.wall
        if spent:
            self.state.budget.elapsed = self.elapsed()
        if self.paused and self.pause_time is None:
            self.pause_time = now
        ending = spent or (self.cfg.hard and self.state.budget.stop) or self.state.error == "evaluator"
        pausing = self.pause_time is not None and now - self.pause_time >= self.cfg.grace
        if ending or pausing:
            self.final_stop = bool(ending)
            for cancel in self.cancellations.values():
                cancel.set()
        if self.cfg.call_timeout is not None:
            for key, cancel in self.cancellations.items():
                if now - self.started[key] >= self.cfg.call_timeout:
                    cancel.set()

    def home(self, call):
        return self.store.path / "calls" / call

    def call(self, request, cancel, root):
        try:
            request = deepcopy(request)
            result = (
                self.state.worker.generate(self.provider, request, cancel, root)
                if request.role == "worker"
                else self.provider.call(request, cancel, root)
            )
            encode(asdict(result))
            return result
        except Exception as exc:
            return Reply(error="provider failure", diagnostic=str(exc), fault="transient")

    def submit(self, eid, artifact, split="training", repeat=None):
        self.watch(self.evaluator.submit(eid, artifact, split, repeat=repeat), ("settle", eid))

    def watch(self, future, job):
        self.jobs[future] = job
        if not self.cfg.ordered:
            # Results are committed in the order they complete, so no track waits for another.
            future.add_done_callback(self.finished.put)

    def settle(self, eid):
        self.event("settle", eid=eid, entry=digest(self.evaluator.results[eid]))

    def receive(self, call, reply):
        reply.fault = fault_of(reply)
        if call in self.stopped:
            # A local assignment stop ends this attempt. It is not an infrastructure failure.
            reply.fault = "output"
            self.stopped.discard(call)
        elif self.final_stop and reply.fault in INFRA:
            reply.export = True
        effect = self.event("reply", call=call, response=asdict(reply), elapsed=self.elapsed(reply.duration))
        if effect.get("evaluation"):
            eid = effect["evaluation"]
            self.submit(eid, self.state.pending[eid][0])
        if effect.get("held"):
            self.hold(call, reply)
        else:
            self.outage_from = None
            self.attempts.pop(call, None)
            if not effect.get("evaluation"):
                shutil.rmtree(self.home(call), ignore_errors=True)

    def hold(self, call, reply):
        fault = reply.fault or "interrupted"
        if fault in ("limit", "auth"):
            self.paused = True
            for cancel in self.cancellations.values():
                cancel.set()
            return
        if fault == "transient":
            now = time.monotonic()
            if self.outage_from is None:
                self.outage_from = now
            remaining = self.cfg.outage - (now - self.outage_from)
            if remaining <= 0:
                self.paused = True
                for cancel in self.cancellations.values():
                    cancel.set()
                return
            attempt = self.attempts.get(call, 0)
            self.attempts[call] = attempt + 1
            delay = min(self.cfg.backoff * (2**attempt), remaining)
            self.watch(self.retry(delay), ("retry", call))
            return
        # Pause, timeout, or crash. Resume restarts the same assignment.
        if not self.recovering:
            self.paused = True

    def retry(self, delay):
        done = Future()

        def run():
            time.sleep(max(delay, 0))
            done.set_result(None)

        threading.Thread(target=run, daemon=True).start()
        return done

    def dispatch(self, pool):
        s = self.state
        if self.paused or s.error or s.budget.stop:
            return
        if not s.tracks and s.next_node() is None and not self.jobs:
            self.submit("initial", self.task.initial)
            return
        for role, actor in s.ready():
            # Agent calls have their own limit. Evaluations in flight never hold a track back.
            if len(s.active) + len(s.held) >= self.agents or self.paused:
                break
            key = s.budget.calls + len(s.active) + 1
            key = f"{s.segment}-{key}"
            if not s.budget.can_admit(key):
                break
            effect = self.event("start", call=key, role=role, actor=actor, began=time.time())
            if effect["status"] != "started":
                break
            request = s.active[key][0]
            self.launch(pool, key, request)

    def launch(self, pool, key, request):
        self.cancellations[key] = threading.Event()
        self.started[key] = time.monotonic()
        root = self.home(key)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.watch(pool.submit(self.call, request, self.cancellations[key], root), ("reply", key))

    def drain_one(self):
        if self.cfg.ordered:
            future = next(iter(self.jobs))
            if not wait([future], timeout=0.05).done:
                return
        else:
            try:
                future = self.finished.get(timeout=0.05)
            except queue.Empty:
                return
        op, key = self.jobs.pop(future)
        result = future.result()
        if op == "reply":
            self.receive(key, result)
            self.cancellations.pop(key, None)
            self.started.pop(key, None)
        elif op == "retry":
            held = self.state.held.get(key)
            ready = key in self.state.budget.active or self.state.budget.admit(key)
            if held and not self.paused and ready:
                self.launch(self._pool, key, held[0])
        else:
            self.settle(key)
            if key.startswith("proposal-"):
                shutil.rmtree(self.home(key.removeprefix("proposal-")), ignore_errors=True)

    def recover(self):
        s = self.state
        for eid, (artifact, *_) in list(s.pending.items()):
            self.submit(eid, artifact)
        began = {
            row["args"]["call"]: row["args"].get("began") or row["effect"].get("began")
            for op, row in self.store.read()
            if op == "start"
        }
        self.recovering = True
        try:
            for call in list(s.active):
                started = began.get(call)
                duration = max(time.time() - started, 0) if started else 0
                self.receive(call, Reply(error="interrupted", fault="interrupted", duration=duration))
        finally:
            self.recovering = False
        if not s.tracks and "initial" in self.evaluator.claims:
            self.submit("initial", self.task.initial)

    def finish(self):
        s = self.state
        reason = s.error or s.budget.stop or ("paused" if self.paused else "rounds")
        if reason != "paused" and s.best and not s.tampered:
            split = "heldout" if s.task.heldout else "training"
            for n in range(len(s.final), s.task.repeats):
                eid = f"final-{s.segment}-{n}"
                repeat = (s.segment - 1) * s.task.repeats + n
                self.evaluator.submit(eid, s.best.artifact, split, repeat=repeat).result()
                self.settle(eid)
                if s.error:
                    reason = s.error
                    break
        if hasattr(self.scorer, "intact") and not self.scorer.intact():
            reason = "evaluator"
        self.event("boundary", reason=reason, elapsed=self.elapsed())
        (self.store.path / "pause").unlink(missing_ok=True)
        report = s.report()
        save_report(self.store, report)
        return report

    def execute(self):
        with self.store.lock(), dedicated(self.cfg.evaluation_parallel) as (cores, pinning):
            self.cores, self.pinning = cores, pinning
            self.open()
            s = self.state
            self.agents = self.cfg.parallel or len(s.tree.leaves)
            self.start_time = self.clock() - s.budget.elapsed if self.clock else 0
            start = len(s.evaluations) - len(s.eval_ids)
            with Evaluator(
                self.store,
                self.task,
                self.scorer,
                self.cfg.evaluations,
                self.cfg.evaluation_parallel,
                start,
                cores,
            ) as ev:
                self.evaluator = ev
                with ThreadPoolExecutor(self.agents) as pool:
                    self._pool = pool
                    self.recover()
                    while True:
                        self.poll()
                        self.dispatch(pool)
                        self.restart(pool)
                        if not self.jobs:
                            break
                        self.drain_one()
                return self.finish()

    def restart(self, pool):
        if self.paused or self.state.error:
            return
        for call, assignment in list(self.state.held.items()):
            if call in self.cancellations or any(job[1] == call for job in self.jobs.values()):
                continue
            if call not in self.state.budget.active and not self.state.budget.admit(call):
                break
            self.launch(pool, call, assignment[0])
