"""Concurrent dispatch, durable transitions, recovery and read-only audit."""

import queue
import shutil
import sys
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor, wait
from copy import deepcopy
from dataclasses import asdict, replace
from importlib.resources import files
from pathlib import Path

from prismtrace import stages, trace
from prismtrace.capture import Tracer
from prismtrace.serialization import digest, encode, parse
from prismtrace.storage import Store

from ..config import Config
from ..evaluation.evaluator import Evaluator, dedicated, journal
from ..evaluation.scoring import Scorer
from ..orchestration.planning import preview
from ..providers.base import ANSWERED, HELD, Reply, fault_of, read_back, unstarted
from ..providers.scripted import Scripted
from ..workers.protocol import text
from ..workers.worker import TEMPLATES
from .state import State

# Seconds between two looks at the file of a working agent. A version is scored when two looks agree on it.
LOOK = 1.0
# Sources whose contents identify the search method. A run replays only against matching digests.
# A changed "runtime" entry can be approved explicitly when resuming.
# A path is relative to prismcore unless it names another package before a colon.
METHODS = {
    "config": "config.py",
    "process": "process.py",
    "serialization": "prismtrace:serialization.py",
    "storage": "prismtrace:storage.py",
    "search": "orchestration/search.py",
    "adaptive": "orchestration/adaptive.py",
    "fork_flush": "orchestration/fork_flush.py",
    "planning": "orchestration/planning.py",
    "protocol": "workers/protocol.py",
    "worker": "workers/worker.py",
    "outline": "workers/outline.py",
    "tune": "workers/tune.py",
    "provider": "providers/base.py",
    "scripted": "providers/scripted.py",
    "cli": "providers/cli.py",
    "codex": "providers/codex.py",
    "claude": "providers/claude.py",
    "cursor": "providers/cursor.py",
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


def source(path):
    package, _, name = path.rpartition(":")
    return (files(package or "prismcore") / name).read_text()


def identity():
    return dict(
        environment=[sys.platform, sys.implementation.name, list(sys.version_info[:3])],
        methods={name: digest(source(path)) for name, path in METHODS.items()},
        prompts=digest(TEMPLATES),
    )


def transition(state, op, args, results=None):
    if op in ("settle", "draft"):
        if results is None or args["eid"] not in results:
            raise ValueError("missing evaluator journal entry")
        entry = results[args["eid"]]
        if digest(entry) != args["entry"]:
            raise ValueError("evaluation ledger mismatch")
        return state.draft(args["call"], entry) if op == "draft" else state.settle(args["eid"], entry)
    if op == "reply":
        args = dict(args, response=state.store.get(args["response"]))
    if op in ("start", "retry", "reply", "boundary", "reconfigure"):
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
        allowed = set(state.pending) | {state.next_draft(call) for call in (*state.active, *state.held)}
        if not state.tracks:
            allowed.add("initial")
        if state.best:
            allowed.add(f"final-{state.segment}-{len(state.final)}")
        if not outstanding <= allowed:
            raise ValueError("unrelated evaluator journal entry")
    elif outstanding or state.active or state.pending or not state.stop:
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
            "boundary", dict(args=dict(paused=True, elapsed=0), effect=state.boundary(paused=True, elapsed=0))
        )
        save_report(child, state.report())
        with Tracer().guarded():
            trace.copy(parent.path, child.path)
        stages.write(child.path, Tracer().guarded)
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
        if config.depth and config.directions:
            task.check_statement()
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
        self.tries = Counter()
        self.tracer = Tracer()
        self.pause_time = None
        self.paused = False
        self.jobs = {}
        self.finished = queue.SimpleQueue()
        self.state = None
        self.outage_from = None
        self.setbacks = {}
        self.final_stop = False
        self.recovering = False
        self.ended = {}  # Per call that the run stopped: why.
        # Of working agents: what each file held at the last look and when, and the last version scored.
        self.looks, self.scored = {}, {}
        self.gained = {}  # When each working agent last saved a better version.
        self.drafting = set()  # Calls with a version being scored.
        self.late = {}  # Replies that wait for such a score.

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
            results = self.evaluator.results if kind in ("settle", "draft") else None
            effect = transition(self.state, kind, args, results)
            self.store.append(kind, dict(args=args, effect=effect))
            if self.pause_when and self.pause_when(self.state):
                self.paused = True
            return effect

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
        spent = bool(self.clock) and self.elapsed() >= self.cfg.wall
        if spent:
            self.state.budget.elapsed = self.elapsed()
        if self.paused and self.pause_time is None:
            self.pause_time = now
        ending = spent or (self.cfg.hard and self.state.budget.stop) or self.state.error == "evaluator"
        pausing = self.pause_time is not None and now - self.pause_time >= self.cfg.grace
        if ending or pausing:
            self.final_stop = bool(ending)
            self.interrupt()
        limit, patience = self.cfg.call_timeout, self.cfg.patience
        for key, cancel in self.cancellations.items():
            if cancel.is_set():
                continue
            if limit is not None and now - self.started[key] >= limit:
                self.end(key, f"stopped at call_timeout after {limit:g} seconds")
            elif patience is not None and key in self.gained and now - self.gained[key] >= patience:
                self.end(key, f"stopped after {patience:g} seconds without a better version")
            elif key in self.looks:
                self.look(key, now)

    def look(self, call, now):
        """Score what a working agent has saved, one version at a time, so a good one is never lost."""
        before, looked = self.looks[call]
        if now - looked < LOOK or call in self.drafting:
            return
        name = self.state.active[call][0].artifact
        text = read_back(name, self.home(call) / "work")[0]
        self.looks[call] = text, now
        # A file that is still changing is not a version yet.
        if text is None or text != before or text == self.scored[call] or not self.task.fits(text):
            return
        # Leave enough of a limited evaluation budget for every round under way and for the final score.
        rounds = 1 + len(self.state.active) + len(self.state.held)
        final = self.task.repeats * len(self.task.instances("heldout" if self.task.heldout else "training"))
        needed = rounds * len(self.task.instances("training")) + final
        if self.evaluator.used + needed > self.cfg.evaluations:
            return
        self.scored[call] = text
        self.submit_draft(call, self.state.next_draft(call), text)

    def submit_draft(self, call, eid, text):
        self.drafting.add(call)
        self.watch(self.evaluator.submit(eid, text), ("draft", (call, eid)))

    def interrupt(self):
        for cancel in self.cancellations.values():
            cancel.set()

    def end(self, call, reason):
        """Stop one call for good. The run and every other call continue."""
        self.ended[call] = reason
        self.cancellations[call].set()

    def home(self, call):
        return self.store.path / "calls" / call

    def call(self, request, cancel, root, number):
        try:
            request = deepcopy(request)
            if request.role == "worker":
                labels = {"call": root.name, "try": number, "track": request.actor, "round": request.round}
                files = dict(request.files)
                with self.tracer.watch(root / "work", files, request.artifact, labels):
                    result = self.state.worker.generate(self.provider, request, cancel, root)
            else:
                result = self.provider.call(request, cancel, root)
            encode(asdict(result))
            return result
        except Exception as exc:
            reason = f"provider failure: {text(str(exc)) or type(exc).__name__}"
            return unstarted(request, root, error=reason, diagnostic=str(exc), fault="transient")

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
        ended = self.ended.pop(call, None)
        if ended and reply.fault in HELD:
            # The run ended this call itself. The provider did not fail.
            reply.fault, reply.error = "timeout", ended
        reply.export = self.final_stop and bool(reply.fault)
        actor = self.state.active[call][0].actor
        effect = self.event("reply", call=call, response=asdict(reply), elapsed=self.elapsed(reply.duration))
        if effect.get("evaluation"):
            eid = effect["evaluation"]
            self.submit(eid, self.state.pending[eid][0])
        held = effect.get("held")
        if not held:
            self.scored.pop(call, None)
        if not held and not effect.get("evaluation"):
            shutil.rmtree(self.home(call), ignore_errors=True)
        if reply.fault in ANSWERED:
            # The model answered. The provider works, and so does this track.
            self.outage_from = None
            self.setbacks.pop(actor, None)
        elif reply.fault == "transient" or (reply.fault == "request" and not held):
            # A held call waits for its next try. A track whose call has ended waits for its next round,
            # because a refused call is free and nothing else would slow the track down.
            self.back_off(actor, ("retry", call) if held else ("rest", actor))
        elif held and not self.recovering:
            if reply.fault != "interrupted":
                # A limit, a refused login or a rejected direction call. Nothing in flight would do better.
                self.interrupt()
            self.paused = True

    def back_off(self, actor, job):
        """Wait before the next call of this actor, or pause when no call has succeeded for too long."""
        now = time.monotonic()
        if self.outage_from is None:
            self.outage_from = now
        remaining = self.cfg.outage - (now - self.outage_from)
        if remaining <= 0:
            self.paused = True
            self.interrupt()
            return
        count = self.setbacks.get(actor, 0)
        self.setbacks[actor] = count + 1
        done = Future()
        timer = threading.Timer(min(self.cfg.backoff * 2**count, remaining), done.set_result, [None])
        timer.daemon = True
        timer.start()
        self.watch(done, job)

    def dispatch(self, pool):
        s = self.state
        if self.paused or s.error or s.budget.stop:
            return
        if (
            not s.tracks
            and (not s.cfg.recon or s.analysis is not None)
            and s.next_node() is None
            and not self.jobs
        ):
            self.submit("initial", self.task.initial)
            return
        resting = {key for op, key in self.jobs.values() if op == "rest"}
        for role, actor in s.ready():
            if actor in resting:
                continue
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
        if self.final_stop:
            # Nothing may start now. The provider only reads back what an earlier try left.
            self.cancellations[key].set()
        self.started[key] = now = time.monotonic()
        if request.role == "worker":
            # How long a round may go on is the run's decision, never the prompt's.
            request = replace(request, steps=self.cfg.round_steps)
            if self.cfg.drafts:
                self.scored.setdefault(key, request.files[request.artifact])
                self.looks[key], self.gained[key] = (None, now), now
        root = self.home(key)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.tries[key] += 1
        job = pool.submit(self.call, request, self.cancellations[key], root, self.tries[key])
        self.watch(job, ("reply", key))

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
        if future not in self.jobs:
            # A timer that was already dropped.
            return
        op, key = self.jobs.pop(future)
        result = future.result()
        if op == "reply":
            for known in (self.cancellations, self.started, self.looks, self.gained):
                known.pop(key, None)
            if key in self.drafting:
                # The score of an earlier version decides what this round leaves behind.
                self.late[key] = result
            else:
                self.receive(key, result)
        elif op == "draft":
            call, eid = key
            effect = self.event("draft", call=call, eid=eid, entry=digest(self.evaluator.results[eid]))
            self.drafting.discard(call)
            if effect["gain"] and call in self.gained:
                self.gained[call] = time.monotonic()
            if call in self.late:
                self.receive(call, self.late.pop(call))
        elif op == "settle":
            self.settle(key)
            if key.startswith("proposal-"):
                shutil.rmtree(self.home(key.removeprefix("proposal-")), ignore_errors=True)

    def recover(self):
        s = self.state
        for eid, (artifact, *_) in list(s.pending.items()):
            self.submit(eid, artifact)
        for eid, claim in list(self.evaluator.claims.items()):
            if eid.startswith("draft-") and eid not in s.evaluations:
                call = eid.removeprefix("draft-").rpartition("-")[0]
                self.submit_draft(call, eid, self.store.get(claim["blob"]))
        began = {}
        for op, row in self.store.read():
            if op in ("start", "retry"):
                call = row["args"]["call"]
                began[call] = row["args"].get("began") or row["effect"].get("began")
                self.tries[call] += 1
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
        # The clock is read once, so the final evaluations cannot change why the run ended.
        elapsed = s.budget.elapsed = self.elapsed()
        if s.ending(self.paused) != "paused" and s.best and not s.tampered:
            split = "heldout" if s.task.heldout else "training"
            for n in range(len(s.final), s.task.repeats):
                eid = f"final-{s.segment}-{n}"
                repeat = (s.segment - 1) * s.task.repeats + n
                self.evaluator.submit(eid, s.best.artifact, split, repeat=repeat).result()
                self.settle(eid)
                if s.error:
                    break
        intact = not hasattr(self.scorer, "intact") or self.scorer.intact()
        self.event("boundary", paused=self.paused, elapsed=elapsed, intact=intact)
        (self.store.path / "pause").unlink(missing_ok=True)
        report = s.report()
        save_report(self.store, report)
        stages.write(self.store.path, self.tracer.guarded)
        return report

    def execute(self):
        with self.store.lock(), dedicated(self.cfg.evaluation_parallel) as (cores, pinning):
            self.cores, self.pinning = cores, pinning
            self.open()
            s = self.state
            self.agents = self.cfg.parallel or len(s.tree.leaves)
            self.start_time = self.clock() - s.budget.elapsed if self.clock else 0
            start = len(s.evaluations) - len(s.eval_ids)
            self.tracer = Tracer(self.store.path, lambda: self.state.budget.tokens)
            with Evaluator(
                self.store,
                self.task,
                self.scorer,
                self.cfg.evaluations,
                self.cfg.evaluation_parallel,
                start,
                cores,
                self.tracer,
            ) as ev:
                self.evaluator = ev
                with ThreadPoolExecutor(self.agents) as pool:
                    self.recover()
                    while True:
                        self.poll()
                        self.restart(pool)
                        self.dispatch(pool)
                        if not self.jobs:
                            break
                        self.drain_one()
                return self.finish()

    def pointless(self, op, key):
        """Whether a job is a timer for a call that can no longer follow, so the run need not wait for it."""
        s = self.state
        if op == "retry":
            return self.paused or self.final_stop
        if op == "rest":
            spent = s.tracks[key].round >= self.cfg.rounds
            return bool(self.paused or s.error or s.budget.stop or spent)
        return False

    def restart(self, pool):
        """Try the held assignments again. They were admitted before, so no spent budget stops them."""
        self.jobs = {future: job for future, job in self.jobs.items() if not self.pointless(*job)}
        if self.paused:
            return
        waiting = {key for op, key in self.jobs.values() if op == "retry"}
        for call, (request, *_) in list(self.state.held.items()):
            if call not in waiting:
                self.event("retry", call=call, began=time.time())
                self.launch(pool, call, request)
