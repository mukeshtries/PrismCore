"""The state machine shared by execution and read-only replay."""

from dataclasses import asdict, dataclass, field
from math import isfinite

from prismtrace.serialization import digest

from ..config import Config
from ..evaluation.evaluator import evaluation_key
from ..evaluation.task import Task
from ..orchestration.policy import BREAKTHROUGH, REDIRECT, Policy
from ..orchestration.search import Candidate, Track, Tree, better, decide, family, gained
from ..providers.base import ANSWERED, HELD, Reply, fault_of
from ..workers.protocol import EXPLORE, OPTIMIZE, directions, text, validate_recon, validate_redirect
from ..workers.worker import Context, Worker, step_error
from . import access
from .accounting import Budget

ROLES = ("recon", "root", "group", "worker", "receiver", "redirect")
DIRECTORS = ("root", "group")


@dataclass
class OpenRound:
    """State of one in-progress multi-step worker round on a track."""

    track: str
    round: int
    kind: str
    home: str
    parent: Candidate
    base: Candidate
    reference: Candidate | None
    note: str | None
    step: int
    max_steps: int
    kept_artifact: str | None
    kept_score: float | None
    kept_status: str | None
    kept_feedback: list
    kept_eid: str | None
    kept_label: str | None
    kept_summary: str
    kept_change: str
    before_artifact: str
    session: str | None
    last_step: dict | None
    last_feedback: list
    summaries: list = field(default_factory=list)
    changes: list = field(default_factory=list)
    in_flight: bool = True
    abort: bool = False
    given: dict = field(default_factory=dict)


def tally():
    return dict(
        calls=0,
        turns=0,
        tokens=0,
        simulated=0,
        reported=0,
        estimated=0,
        cost=0,
        cached_input_subset=0,
        reasoning_subset=0,
        input=0,
        output=0,
        cached_input=0,
    )


class State:
    def __init__(self, store, header, worker=None, replay=False):
        self.store, self.header, self.replay = store, header, replay
        self.provider = header["provider"]
        self.runtime = header["identity"]["methods"]["runtime"]
        self.task = Task(**header["task"])
        self.metric = self.task.metric
        self.cfg = Config(**header["config"])
        self.tree = Tree(self.cfg)
        self.policy = Policy(self.cfg, self.metric)
        self.analysis = None
        self.redirections = []
        self.worker = worker or Worker(Context(self.task))
        self.directions = {}
        self.tracks = {}
        self.open_rounds = {}
        self.active = {}
        self.held = {}
        # Per unfinished call: its last failure, how many transient ones in a row, and when they began.
        self.failures = {}
        self.successes = 0
        self.pending = {}
        # Per unfinished receiver or redirect call: its track, the families it may move the track to, and
        # the offers that may not become a starting candidate.
        self.claims = {}
        self.candidates = {}
        self.best = None
        self.trace = []
        self.decisions = []
        self.events = []
        self.triggers = {}  # Per exchange: what caused it.
        self.stop = None
        self.error = None
        self.tampered = False
        self.inherited = None
        self.segment = 0
        self.evaluations = {}
        self.final = []
        self.finished = False
        self.commands = []
        self.access = []
        self.tools = {}
        self.reset_accounting()

    def reset_accounting(self):
        self.budget = Budget(self.cfg)
        self.calls = dict.fromkeys(ROLES, 0)
        self.roles = {r: tally() for r in ROLES}
        self.actors = {}
        self.instance_evaluations = self.cache_hits = self.offer_slots = 0
        self.repeated_offers = 0
        self.eval_ids = set()
        self.unique = set()
        self.segment += 1

    def blob(self, data):
        if self.replay:
            key = digest(data)
            try:
                stored = self.store.get(key)
            except OSError:
                stored = None
            if stored != data:
                raise ValueError("replay blob mismatch")
            return key
        return self.store.put(data)

    def cross(self):
        triggered = []
        if self.budget.stop or self.error:
            return triggered
        for event in self.policy.exchanges(self.tracks):
            time = event["time"]
            self.triggers[time] = event["trigger"]
            # A breakthrough does not wait behind older offers, or for the next round of a track that has
            # already decided before this one.
            urgent = event["trigger"] == BREAKTHROUGH
            snapshot = {}
            for name, batch in event["batches"].items():
                track = self.tracks[name]
                track.queue.insert(0 if urgent else len(track.queue), (time, batch))
                track.served = track.served and not urgent
                snapshot[name] = {slot: c.id for slot, c in batch.items()}
            self.events.append(time)
            triggered.append(dict(event, batches=snapshot))
        return triggered

    def judge(self, track, batch):
        """Remember the offers of a decided batch, and drop them from the batches that still wait."""
        track.judged |= {offer.artifact for offer in batch.values()}
        waiting, repeated = [], []
        for time, queued in track.queue:
            fresh = track.fresh(queued)
            repeated += [[time, slot] for slot in queued if slot not in fresh]
            if fresh:
                waiting.append((time, fresh))
        track.queue = waiting
        self.repeated_offers += len(repeated)
        return repeated

    def families(self, track):
        """Every family the track builds on, or may move to when its unfinished call ends."""
        building = [track.best]
        if track.pair is not None:
            building.append(track.pair[0])
        if self.policy.in_speculative(track.name):
            building.append(self.policy.speculative[track.name].candidate)
        if track.name in self.open_rounds:
            building.append(self.open_rounds[track.name].parent)
        found = {family(self.candidates, candidate) for candidate in building}
        for name, claimed, _ in self.claims.values():
            if name == track.name:
                found |= claimed
        return found - {None}

    def room(self, track, offer):
        """Whether the track may continue from the offer. At most half the tracks share a family."""
        line = family(self.candidates, offer)
        if line is None or line in self.families(track):
            return True
        others = sum(line in self.families(t) for t in self.tracks.values() if t is not track)
        return others < max(1, len(self.tracks) // 2)

    def next_node(self):
        return next((node for node in self.tree.nodes if node + (0,) not in self.directions), None)

    def ready(self):
        if self.budget.stop or self.error:
            return []
        if not self.tracks:
            if self.analysis is None:
                return [("recon", "recon")] if not self.active and not self.held else []
            node = self.next_node()
            if node is not None and not self.active and not self.held:
                return [
                    (
                        "root" if not node else "group",
                        "root" if not node else ".".join(str(x + 1) for x in node),
                    )
                ]
            return []
        ready = []
        continuing = [self.tracks[name] for name, r in self.open_rounds.items() if not r.in_flight]
        for t in self.policy.order(continuing, self.tracks):
            ready.append(("worker", t.name))
        for t in self.policy.order([t for t in self.tracks.values() if not t.busy], self.tracks):
            turn = self.turn(t)
            if turn == REDIRECT:
                role = "redirect"
            elif turn == EXPLORE and self.waits(t):
                role = "receiver"
            else:
                role = "worker"
            ready.append((role, t.name))
        return ready

    def turn(self, track):
        """What the policy has the track do next. An optimize round counts as running until it ends."""
        running = {r.parent.artifact for r in self.open_rounds.values() if r.kind == OPTIMIZE}
        return self.policy.turn(track, self.tracks, running)

    def waits(self, track):
        """Whether a batch of offers is due. A track takes at most one before each round."""
        unfinished = track.pair is not None or self.policy.in_speculative(track.name)
        return bool(track.queue) and not track.served and not unfinished

    def take(self, track):
        time, batch = track.queue.pop(0)
        track.served = True
        self.offer_slots += len(batch)
        return time, batch

    def decided(self, track, round, time, status, rows, reason=None, limited=False):
        self.decisions.append(
            dict(
                track=track.name,
                round=round,
                time=time,
                trigger=self.triggers.get(time),
                status=status,
                reason=reason,
                limited=limited,
                actions=rows,
            )
        )

    def start(self, call, role, actor, began=0):
        if (role, actor) not in self.ready() or not self.budget.admit(call):
            raise ValueError("invalid assignment admission")
        context = self.worker.context
        parent = ref = batch = node = time = None
        home = call
        if role == "recon":
            limits = (self.task.evaluator or {}).get("limits")
            request = context.recon(limits)
        elif role in ("root", "group"):
            node = self.next_node()
            request = context.split(
                role, actor, self.cfg.k, self.directions[node] if node else None, analysis=self.analysis
            )
        else:
            t = self.tracks[actor]
            if role == "receiver":
                time, batch = self.take(t)
                stronger = {s: c for s, c in batch.items() if better(self.metric, c.score, t.best.score)}
                barred = {slot for slot, offer in stronger.items() if not self.room(t, offer)}
                lines = {family(self.candidates, c) for s, c in stronger.items() if s not in barred}
                self.claims[call] = actor, lines, barred
                request = context.receiver(t, batch, self.metric, self.candidates, barred, self.analysis)
            elif role == "redirect":
                open_to = {n: o for n, o in self.tracks.items() if o is not t and self.room(t, o.best)}
                batch = self.policy.frontier(t, open_to)
                lines = {family(self.candidates, c) for c in batch.values()}
                self.claims[call] = actor, lines, set()
                request = context.redirect(
                    t, batch, self.metric, self.tracks, self.policy.ideas, self.analysis
                )
            elif actor in self.open_rounds:
                open_round = self.open_rounds[actor]
                if open_round.in_flight:
                    raise ValueError("invalid assignment admission")
                open_round.step += 1
                open_round.in_flight = True
                if open_round.kind == OPTIMIZE:
                    open_round.before_artifact = open_round.kept_artifact
                request = self.worker.next_step(t, open_round)
                if request.session and not self.store.holds(request.session):
                    raise ValueError(f"the saved session of {open_round.parent.id} is missing")
                open_round.given.update(request.files)
                if open_round.kind == EXPLORE:
                    open_round.given[self.task.artifact] = open_round.before_artifact
                parent, ref, home = open_round.parent, open_round.reference, open_round.home
            else:
                kind = self.turn(t)
                request, parent, ref = self.worker.assignment(
                    t, self.candidates, self.policy, kind, self.analysis
                )
                note = request.files.get("reference/note.md")
                if request.session and not self.store.holds(request.session):
                    raise ValueError(f"the saved session of {parent.id} is missing")
                base = t.best if better(self.metric, t.best.score, parent.score) else parent
                if kind == OPTIMIZE:
                    kept = dict(
                        kept_artifact=parent.artifact,
                        kept_score=parent.score,
                        kept_status=parent.status,
                        kept_feedback=parent.feedback,
                        kept_eid=parent.evaluation,
                        kept_label=parent.id,
                        kept_summary=parent.summary,
                        kept_change=parent.change,
                    )
                    max_steps = self.cfg.optimize_steps
                else:
                    kept = dict(
                        kept_artifact=None,
                        kept_score=None,
                        kept_status=None,
                        kept_feedback=[],
                        kept_eid=None,
                        kept_label=None,
                        kept_summary="",
                        kept_change="",
                    )
                    max_steps = 1 + self.cfg.explore_fixes
                self.open_rounds[actor] = OpenRound(
                    track=actor,
                    round=request.round,
                    kind=kind,
                    home=call,
                    parent=parent,
                    base=base,
                    reference=ref,
                    note=note,
                    step=1,
                    max_steps=max_steps,
                    before_artifact=parent.artifact,
                    session=request.session,
                    last_step=None,
                    last_feedback=parent.feedback,
                    given=dict(request.files),
                    **kept,
                )
                home = call
            t.busy = True
        self.active[call] = (request, parent, ref, batch, node, time)
        # The manifest lets replay rebuild this request and compare every file with what was stored.
        return dict(
            status="started",
            prompt=self.blob(request.prompt),
            files={path: self.blob(content) for path, content in sorted(request.files.items())},
            artifact=request.artifact,
            agent=request.agent,
            role=role,
            actor=actor,
            round=request.round,
            kind=request.kind,
            step=request.step,
            home=home,
            session=request.session,
            parent=parent and parent.id,
            reference=ref and ref.id,
            began=began,
            milestone=time,
            reservation=self.cfg.reserve,
        )

    def retry(self, call, began=0):
        """Another try of a held assignment. It is a call in flight again."""
        assignment = self.held.pop(call)
        self.active[call] = assignment
        request = assignment[0]
        return dict(
            role=request.role, actor=request.actor, round=request.round, step=request.step, began=began
        )

    def charge(self, call, request, reply):
        role = request.role
        charge = self.budget.charge(
            role, reply.turns, reply.duration, key=call, refused=reply.refused, simulated=not self.cfg.live
        )
        self.calls[role] += 1
        if request.actor in self.tracks:
            self.tracks[request.actor].cost += charge["tokens"]
        for row in (self.roles[role], self.actors.setdefault(request.actor, tally())):
            row["calls"] += 1
            for key in (
                "turns",
                "tokens",
                "reported",
                "estimated",
                "simulated",
                "cost",
                "cached_input_subset",
                "reasoning_subset",
                "input",
                "output",
                "cached_input",
            ):
                row[key] += charge[key] or 0
        return charge

    def observe(self, call, request, result):
        """Tool use is normal. Keep it for the report and for the access audit."""
        for event in result.events:
            kind = event.get("type") if isinstance(event, dict) else None
            kind = kind if isinstance(kind, str) else "unknown"
            self.tools[kind] = self.tools.get(kind, 0) + 1
        events = [event for event in result.events if isinstance(event, dict)]
        self.commands.append(
            dict(call=call, actor=request.actor, role=request.role, workspace=result.workspace, events=events)
        )

    def proposal(self, request, before_artifact, result):
        """The candidate a worker left behind, or the exact reason there is none to evaluate."""
        if result.artifact is None:
            missing = result.artifact_error or "no artifact was collected"
            return None, f"{result.error}, and {missing}" if result.error else missing
        if result.error and result.artifact == before_artifact:
            return None, f"{result.error}, and {request.artifact} was left unchanged"
        if not self.task.fits(result.artifact):
            size = len(result.artifact.encode())
            return (
                None,
                f"{request.artifact} is {size} bytes, over the task's limit of {self.task.artifact_bytes}",
            )
        return result.artifact, None

    def fail(self, call, role, fault, reason):
        """Record a failure. Returns whether the assignment is held for another try."""
        row = self.failures.setdefault(call, dict(count=0, since=self.successes))
        row.update(fault=fault, reason=reason)
        if fault == "transient":
            if not row["count"]:
                row["since"] = self.successes
            row["count"] += 1
        if role in DIRECTORS:
            # No track can run without its direction, so only the run can stop waiting for one.
            return fault != "output"
        if fault != "transient":
            return fault in HELD
        others = [f for key, f in self.failures.items() if key != call and f["count"]]
        # Others have succeeded since this call began to fail, and none has begun to fail since then.
        alone = row["since"] < self.successes and all(f["since"] < self.successes for f in others)
        return row["count"] < self.cfg.call_failures or not alone

    def reply(self, call, response, elapsed):
        request, parent, ref, batch, node, time = self.active.pop(call)
        result = Reply(**response)
        if elapsed < self.budget.elapsed or not isfinite(elapsed):
            raise ValueError("invalid clock")
        self.budget.elapsed = elapsed
        charge = self.charge(call, request, result)
        self.observe(call, request, result)
        role, actor = request.role, request.actor
        effect = dict(charge=charge, triggered=self.cross(), status="ok")
        fault = fault_of(result)
        # A changed evaluator ends the run for good, so nothing would go on with a held assignment.
        if fault and self.fail(call, role, fault, result.error or fault) and not self.error:
            # Keep the assignment. The round, the history and any combination or batch stay as they were.
            self.held[call] = (request, parent, ref, batch, node, time)
            # The assignment is still in flight, so a spent budget must not drop it.
            self.budget.active.add(call)
            effect.update(status=fault, reason=result.error or fault, held=True)
            return effect
        self.failures.pop(call, None)
        _, _, barred = self.claims.pop(call, (None, None, ()))
        if fault in ANSWERED:
            # The model answered, whatever the answer was worth.
            self.successes += 1
        failed = result.error or result.refused
        if role == "recon":
            try:
                if failed:
                    raise ValueError(result.error or "the call was refused")
                parsed = validate_recon(result.body)
                self.analysis = (
                    f"## Bottlenecks\n\n{parsed['bottlenecks']}\n\n"
                    f"## Opportunities\n\n{parsed['opportunities']}\n\n"
                    f"## Brief\n\n{parsed['brief']}"
                )
                effect["analysis"] = self.blob(self.analysis)
            except ValueError as problem:
                self.analysis = ""
                effect.update(status="provider_error" if failed else "protocol_error", reason=str(problem))
        elif role in DIRECTORS:
            try:
                if failed:
                    raise ValueError(result.error or "the call was refused")
                rows = directions(result.body, self.cfg.k)
                self.directions.update({node + (i,): row for i, row in enumerate(rows)})
                effect["directions"] = rows
            except ValueError as problem:
                effect.update(status="provider_error" if failed else "protocol_error", reason=str(problem))
                self.error = self.error or "invalid_direction"
        elif role == "redirect":
            track = self.tracks[actor]
            try:
                if failed:
                    raise ValueError(result.error or "the call was refused")
                taken = [other.direction for other in self.tracks.values()]
                picked = validate_redirect(result.body, batch, taken)
                track.direction = picked["direction"]
                self.policy.mark_redirected(track)
                seed_id = None
                if picked["seed"] != "self":
                    seed_candidate = batch[picked["seed"]]
                    seed_id = seed_candidate.id
                    track.record(seed_candidate, self.metric, imported=True)
                entry = dict(
                    track=track.name,
                    round=request.round,
                    diagnosis=picked["diagnosis"],
                    direction=picked["direction"],
                    seed=picked["seed"],
                    seed_id=seed_id,
                )
                self.redirections.append(entry)
                effect["status"] = "redirected"
                effect["redirection"] = entry
            except ValueError as problem:
                self.policy.mark_redirected(track)
                effect.update(status="provider_error" if failed else "protocol_error", reason=str(problem))
            track.busy = False
        elif role == "receiver":
            track = self.tracks[actor]
            try:
                if failed:
                    raise ValueError(result.error or "the call was refused")
                effect["status"] = decide(track, batch, result.body, self.metric, barred)
                effect["repeated"] = self.judge(track, batch)
            except ValueError as problem:
                effect.update(status="provider_error" if failed else "protocol_error", reason=str(problem))
            track.busy = False
            applied = effect["status"] in ("combine", "applied", "redundant")
            rows = result.body["decisions"] if applied else []
            # Whether the limit on a family, and not the score, chose the starting candidate.
            limited = effect["status"] == "combine" and any(
                row["action"] == "combine" and row["slot"] in barred for row in rows
            )
            effect["limited"] = limited
            self.decided(track, request.round, time, effect["status"], rows, effect.get("reason"), limited)
        else:
            r = self.open_rounds[actor]
            if result.session:
                r.session = result.session
            artifact, reason = self.proposal(request, r.before_artifact, result)
            body = result.body if isinstance(result.body, dict) else {}
            abort = fault in ("request", "transient")
            if reason is None:
                eid = f"proposal-{call}"
                # An agent that crashed left no summary. The next one should know why.
                notes = text(body.get("summary")) or result.error, text(body.get("change"))
                if abort:
                    r.abort = True
                self.pending[eid] = (artifact, request, actor, notes, result.session)
                effect.update(evaluation=eid, artifact=self.blob(artifact))
            else:
                status = "provider_error" if failed else "protocol_error"
                effect.update(status=status, reason=reason)
                r.last_feedback = []
                step_result = dict(
                    step=r.step,
                    score=None,
                    status=status,
                    kept=False,
                    restored=r.kind == OPTIMIZE,
                    kept_score=r.kept_score,
                    error=reason,
                )
                r.last_step = step_result
                effect["step_result"] = step_result
                ending = abort or r.step >= r.max_steps or bool(self.budget.stop or self.error)
                if ending:
                    effect["stop"] = self.finish_round(actor, fallback_status=status, fallback_reason=reason)
                    effect["closed_home"] = r.home
                else:
                    r.in_flight = False
        if self.budget.stop or self.error:
            closed = self.close_idle_rounds()
            if closed:
                effect["closed"] = closed
        return effect

    def close_idle_rounds(self):
        """Close any open rounds that are between steps when the run can no longer start new steps."""
        closed = []
        for actor in sorted(list(self.open_rounds)):
            r = self.open_rounds[actor]
            if not r.in_flight:
                home = r.home
                closed.append((home, self.finish_round(actor)))
        return closed

    def finish_round(self, actor, *, fallback_status="provider_error", fallback_reason="round failed"):
        r = self.open_rounds.pop(actor)
        if r.kept_artifact is not None:
            code = r.kept_artifact
            score = r.kept_score
            status = r.kept_status
            feedback = r.kept_feedback
            eid = r.kept_eid
            summary = r.kept_summary or (r.summaries[-1] if r.summaries else "")
            if len(r.changes) == 1:
                change = r.changes[0][1]
            elif r.changes:
                change = "; ".join(f"Step {n}: {c}" for n, c in r.changes)
            else:
                change = r.kept_change
        else:
            code = None
            score = None
            status = fallback_status
            feedback = []
            eid = None
            summary = fallback_reason
            change = ""
        return self.record(
            actor,
            r.round,
            r.kind,
            r.home,
            r.parent,
            r.reference,
            r.note,
            code,
            score,
            status,
            summary,
            change,
            feedback,
            eid,
            r.session,
            r.last_step,
        )

    def record(
        self,
        actor,
        round_number,
        kind,
        home,
        parent,
        ref,
        note,
        code,
        score,
        status,
        summary,
        change,
        feedback,
        eid,
        session,
        last_step,
    ):
        t = self.tracks[actor]
        t.busy = False
        cid = f"{actor}:{round_number}"
        # A round that goes on with an unfinished branch has to beat the track's best, not the branch.
        base = t.best if better(self.metric, t.best.score, parent.score) else parent
        cost, t.cost = t.cost, 0
        candidate = Candidate(
            cid,
            code or "",
            score,
            actor,
            t.direction,
            summary,
            change,
            feedback,
            status,
            parent.id,
            ref and ref.id,
            eid,
            base.id,
            gained(self.metric, score, base.score),
            kind,
            session or None,
            last_step,
        )
        self.candidates[cid] = candidate
        if ref is not None:
            t.combined.append(
                dict(
                    note=note,
                    start_score=parent.score,
                    score=score,
                    status=status,
                    improved=better(self.metric, score, parent.score),
                )
            )
        local = t.record(candidate, self.metric)
        global_gain = better(self.metric, score, self.best.score if self.best else None)
        worth = self.policy.record_attempt(t, candidate, parent, ref, base, cost, local, global_gain)
        tie = (
            self.best
            and score is not None
            and score == self.best.score
            and self.best.author != "initial"
            and candidate.author < self.best.author
        )
        if global_gain or tie:
            self.best = candidate
        row = dict(
            id=cid,
            kind=kind,
            parent=parent.id,
            reference=ref and ref.id,
            score=score,
            status=status,
            local=local,
            gain=candidate.gain,
            cost=cost,
            progress=worth,
            tokens=self.budget.tokens,
            best=self.best and self.best.score,
        )
        row["global"] = global_gain
        self.trace.append(row)
        return dict(
            reason=status,
            home=home,
            artifact=self.blob(code) if code is not None else None,
            evaluation=eid,
            export=t.best.id if t.best.score is not None else None,
            attempt=row,
            triggered=self.cross(),
        )

    def account(self, eid, entry, artifact, split="training", repeat=None):
        """Check one result of the evaluator against what it was asked, and charge it."""
        if eid in self.evaluations or entry["id"] != eid:
            raise ValueError("repeated evaluation")
        instances = self.task.instances(split)
        key = evaluation_key(self.header["evaluator"], split, instances, artifact, repeat)
        if (
            entry["artifact"] != artifact
            or entry["key"] != key
            or entry["split"] != split
            or entry["identity"] != self.header["evaluator"]
            or entry["repeat"] != repeat
            or entry["count"] != len(instances)
            or entry["charge"] != (0 if entry["hit"] else len(instances))
        ):
            raise ValueError("evaluation identity or charge mismatch")
        self.evaluations[eid] = entry
        self.eval_ids.add(eid)
        self.instance_evaluations += entry["charge"]
        self.cache_hits += int(entry["hit"])
        data = entry["result"]
        if data["status"] == "tampered":
            self.tampered = True
            self.error = "evaluator"
        effect = dict(
            evaluation=eid,
            hit=entry["hit"],
            charge=entry["charge"],
            score=data["score"],
            status=data["status"],
            feedback=self.blob(data["feedback"]),
        )
        return effect, data

    def settle(self, eid, entry):
        if eid == "initial":
            if self.tracks or self.next_node() is not None or self.analysis is None:
                raise ValueError("initial evaluation out of order")
            artifact = self.task.initial
        elif eid.startswith("final-"):
            if (
                not self.best
                or eid != f"final-{self.segment}-{len(self.final)}"
                or len(self.final) >= self.task.repeats
            ):
                raise ValueError("invalid final repeat")
            artifact = self.best.artifact
        else:
            artifact, req, actor, notes, session = self.pending.pop(eid)
        final = eid.startswith("final-")
        split = "heldout" if final and self.task.heldout else "training"
        repeat = (self.segment - 1) * self.task.repeats + len(self.final) if final else None
        effect, data = self.account(eid, entry, artifact, split, repeat)
        status, score, feedback = data["status"], data["score"], data["feedback"]
        if final:
            self.final.append(score)
        elif eid == "initial":
            c = Candidate(
                "initial",
                artifact,
                score,
                "initial",
                {},
                "Initial artifact",
                "Start",
                feedback,
                status,
                evaluation=eid,
            )
            self.candidates[c.id] = c
            self.best = c if score is not None else None
            for name, path in self.tree.paths.items():
                direction = self.directions.get(path, {})
                self.tracks[name] = Track(name, direction, c, judged={c.artifact})
            effect["triggered"] = self.cross()
        else:
            if entry["charge"]:
                self.unique.add(entry["key"])
            r = self.open_rounds[actor]
            if session:
                r.session = session
            r.before_artifact = artifact
            r.last_feedback = feedback
            summary, change = notes
            if summary:
                r.summaries.append(summary)
            if change:
                r.changes.append((r.step, change))
            err = step_error(status, feedback)
            if r.kind == OPTIMIZE:
                kept = status == "ok" and better(self.metric, score, r.kept_score)
                if kept:
                    r.kept_artifact = artifact
                    r.kept_score = score
                    r.kept_status = status
                    r.kept_feedback = feedback
                    r.kept_eid = eid
                    r.kept_label = f"{actor}:{r.round}.{r.step}"
                    r.kept_summary = summary
                    r.kept_change = change
                step_result = dict(
                    step=r.step,
                    score=score,
                    status=status,
                    kept=kept,
                    restored=not kept,
                    kept_score=r.kept_score,
                    error=err,
                )
                r.last_step = step_result
                ending = r.step >= r.max_steps or r.abort or bool(self.budget.stop or self.error)
            else:
                is_best = r.kept_artifact is None or (
                    status == "ok" and better(self.metric, score, r.kept_score)
                )
                if is_best:
                    r.kept_artifact = artifact
                    r.kept_score = score
                    r.kept_status = status
                    r.kept_feedback = feedback
                    r.kept_eid = eid
                    r.kept_label = f"{actor}:{r.round}.{r.step}"
                    r.kept_summary = summary
                    r.kept_change = change
                beat_base = status == "ok" and better(self.metric, score, r.base.score)
                ending = beat_base or r.step >= r.max_steps or r.abort or bool(self.budget.stop or self.error)
                kept = True if not ending else is_best
                step_result = dict(
                    step=r.step,
                    score=score,
                    status=status,
                    kept=kept,
                    restored=ending and not is_best,
                    kept_score=r.kept_score,
                    error=err,
                )
                r.last_step = step_result
            effect["step_result"] = step_result
            if ending:
                effect["stop"] = self.finish_round(actor)
                effect["closed_home"] = r.home
            else:
                r.in_flight = False
            if self.budget.stop or self.error:
                closed = self.close_idle_rounds()
                if closed:
                    effect["closed"] = closed
        return effect

    def ending(self):
        """Why the segment ends. This is the only place that decides it.

        Only an error or the token budget ends a run. Anything else is a pause. A held assignment or an
        open multi-step round is unfinished work, so a segment that has one can only pause. Resume
        finishes it, and the run then ends with the reason that applies.
        """
        return "paused" if (self.held or self.open_rounds) else self.error or self.budget.stop or "paused"

    def boundary(self, elapsed, intact=True):
        if self.active or self.pending:
            raise ValueError("incomplete wake")
        if elapsed < self.budget.elapsed or not isfinite(elapsed):
            raise ValueError("invalid clock")
        self.budget.elapsed = elapsed
        if not intact:
            # Only a changed evaluator invalidates results.
            self.tampered = True
            self.error = "evaluator"
        self.stop = self.ending()
        self.finished = self.stop != "paused"
        # The access audit is observational. Its findings are reported and change nothing else.
        findings = access.audit(self.commands, self.task.toolchain)
        self.commands = []
        self.access += findings
        return dict(
            reason=self.stop,
            held=self.waiting(),
            winner=self.best.id if self.best and not self.tampered else None,
            unserved={t.name: [m for m, _ in t.queue] for t in self.tracks.values() if t.queue},
            access=findings,
        )

    def waiting(self):
        """The held assignments and why each one is not finished."""
        return [
            dict(
                call=call,
                role=request.role,
                actor=request.actor,
                round=request.round,
                step=request.step,
                fault=self.failures[call]["fault"],
                reason=self.failures[call]["reason"],
                failures=self.failures[call]["count"],
            )
            for call, (request, *_) in self.held.items()
        ]

    def reconfigure(self, config, approval, fork=False, provider=None, runtime=None):
        cfg = Config(**config)
        old = self.cfg.record()
        diff = {k for k, v in cfg.record().items() if old[k] != v}
        if diff & {"k", "depth", "seed", "live", "harness"}:
            raise ValueError("incompatible search identity")
        if provider is not None and provider != self.provider:
            diff.add("provider")
        if runtime is not None and runtime != self.runtime:
            diff.add("runtime")
        if not fork and diff and not (isinstance(approval, str) and approval.strip()):
            raise ValueError("identity change requires explicit approval")
        if self.active or self.pending or not self.stop or (self.finished and not fork):
            raise ValueError("dirty or completed run")
        if not fork and diff & {"tokens", "prices"}:
            raise ValueError("use fork for a different budget")
        if fork:
            previous = self.inherited or {}
            inherited = dict(
                **self.usage(),
                instance_evaluations=self.instance_evaluations,
                calls=self.calls.copy(),
                prefix=self.segment,
            )
            for name, value in previous.items():
                if name == "calls":
                    for role, count in value.items():
                        inherited["calls"][role] += count
                elif name != "prefix" and value is not None and inherited[name] is not None:
                    inherited[name] += value
            self.inherited = inherited
            self.reset_accounting()
            # A spent budget or a failed start belongs to the parent. The fork begins again.
            self.error = None
            self.events = []
            self.final = []
        self.cfg = cfg
        if provider is not None:
            self.provider = provider
        if runtime is not None:
            self.runtime = runtime
        self.tree = Tree(cfg)
        self.budget.cfg = cfg
        self.policy.cfg = cfg
        if fork:
            self.policy.reset_for_fork()
            for t in self.tracks.values():
                t.queue.clear()
        self.stop = None
        self.finished = False
        return dict(changes=sorted(diff), approval=approval)

    def usage(self):
        b = self.budget
        return dict(
            tokens=b.tokens,
            reported=b.reported,
            estimated=b.estimated,
            simulated=b.simulated,
            overrun=max(0, b.tokens - self.cfg.tokens),
            cost=b.cost,
            elapsed=b.elapsed,
        )

    def report(self):
        winner = None
        if self.best and not self.tampered:
            winner = asdict(self.best)
            winner.pop("feedback")
            winner.pop("last_step")
            ancestors = {}
            todo = [self.best.id]
            while todo:
                c = self.candidates[todo.pop()]
                if c.id in ancestors:
                    continue
                ancestors[c.id] = dict(parent=c.parent, reference=c.reference, author=c.author, score=c.score)
                todo.extend(x for x in (c.parent, c.reference) if x)
            winner["ancestry"] = ancestors
        final_score = (
            sum(self.final) / len(self.final)
            if self.final and None not in self.final and len(self.final) == self.task.repeats
            else None
        )
        return dict(
            stop=self.stop,
            held=self.waiting(),
            live=self.cfg.live,
            model=self.cfg.model,
            provider=self.provider,
            calls=self.calls,
            usage=self.usage(),
            roles=self.roles,
            actors=self.actors,
            trace=self.trace,
            decisions=self.decisions,
            milestones=self.events,
            winner=winner,
            final_score=final_score,
            final_repeats=self.final,
            inherited=self.inherited,
            instance_evaluations=self.instance_evaluations,
            cache_hits=self.cache_hits,
            unique_evaluated_proposals=len(self.unique),
            tokens_per_unique_proposal=self.budget.tokens / len(self.unique) if self.unique else None,
            offer_slots=self.offer_slots,
            repeated_offers=self.repeated_offers,
            failed_attempts=sum(x["score"] is None for x in self.trace),
            tool_events=self.tools,
            access_audit=self.access,
            evaluator_tampered=self.tampered,
            evaluation=self.header["evaluation"],
            unserved={t.name: [time for time, _ in t.queue] for t in self.tracks.values() if t.queue},
            analysis=self.analysis,
            redirections=self.redirections,
        )
