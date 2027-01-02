"""The state machine shared by execution and read-only replay."""

from dataclasses import asdict, dataclass
from math import isfinite

from prismtrace.serialization import digest

from ..config import Config
from ..evaluation.evaluator import evaluation_key
from ..evaluation.task import Task
from ..orchestration.adaptive import BREAKTHROUGH, AdaptivePolicy, Progress
from ..orchestration.fork_flush import ForkFlush
from ..orchestration.search import (
    Candidate,
    Schedule,
    Track,
    Tree,
    better,
    decide,
    family,
    gained,
    rule,
)
from ..providers.base import ANSWERED, HELD, Reply, fault_of
from ..workers.protocol import CHOICES, directions, text, validate_recon, validate_redirect
from ..workers.worker import Context, Worker
from . import access
from .accounting import Budget

ROLES = ("root", "group", "worker", "receiver")
DIRECTORS = ("root", "group")


@dataclass(frozen=True)
class Draft:
    """The best version that a worker has saved so far in an unfinished round."""

    artifact: str
    score: float
    status: str
    feedback: list
    evaluation: str


def remark(summary, sentence):
    """A worker's summary with one sentence of the run's own after it."""
    return f"{summary.rstrip().removesuffix('.')}. {sentence}" if summary.strip() else sentence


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
        self.adaptive = AdaptivePolicy(self.cfg, self.metric) if self.cfg.method == "adaptive" else None
        self.schedule = self.scheduler()
        self.analysis = None
        self.redirections = []
        self.worker = worker or Worker(Context(self.task))
        self.directions = {}
        self.tracks = {}
        self.active = {}
        self.held = {}
        # Per unfinished call: its last failure, how many transient ones in a row, and when they began.
        self.failures = {}
        self.successes = 0
        self.pending = {}
        # Per unfinished worker call: how many of its versions were scored, which were new, and the best one.
        self.drafts = {}
        # Per unfinished receiver or redirect call: its track, the families it may move the track to, and
        # the offers that may not become a starting candidate.
        self.claims = {}
        self.candidates = {}
        self.best = None
        self.trace = []
        self.decisions = []
        self.events = []
        self.triggers = {}  # Per exchange of the progress schedule: what caused it.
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

    def scheduler(self):
        if self.cfg.method == "fork-flush":
            return ForkFlush(self.cfg.tokens, self.metric)
        if self.cfg.schedule == "progress":
            return Progress(self.adaptive)
        return Schedule(self.tree, self.metric)

    def reset_accounting(self):
        self.budget = Budget(self.cfg)
        roles = list(ROLES)
        if self.cfg.recon:
            roles.append("recon")
        if self.cfg.method == "adaptive":
            roles.append("redirect")
        self.calls = dict.fromkeys(roles, 0)
        self.roles = {r: tally() for r in roles}
        self.actors = {}
        self.instance_evaluations = self.cache_hits = self.offer_slots = 0
        self.adoptions = self.repeated_offers = 0
        self.drafts_scored = self.drafts_kept = 0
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
        for event in self.schedule.cross(self.budget.tokens, self.tracks):
            time = event["time"]
            self.triggers[time] = event.get("trigger")
            # A breakthrough does not wait behind older offers, or for the next round of a track that has
            # already decided before this one.
            urgent = event.get("trigger") == BREAKTHROUGH
            snapshot, repeated = {}, {}
            for name, batch in event["batches"].items():
                track = self.tracks[name]
                # The exchange rules make no call, so a repeated offer costs them nothing.
                fresh = track.fresh(batch) if self.cfg.exchange == "orchestrator" else batch
                if fresh:
                    track.queue.insert(0 if urgent else len(track.queue), (time, fresh))
                    track.served = track.served and not urgent
                if len(fresh) < len(batch):
                    repeated[name] = [slot for slot in batch if slot not in fresh]
                snapshot[name] = {slot: c.id for slot, c in fresh.items()}
            self.repeated_offers += sum(map(len, repeated.values()))
            self.events.append(time)
            triggered.append(dict(event, batches=snapshot, repeated=repeated))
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
        if self.adaptive is not None and self.adaptive.in_speculative(track.name):
            building.append(self.adaptive.speculative[track.name].candidate)
        assignments = [row[:2] for row in (*self.active.values(), *self.held.values())]
        assignments += [row[1:3] for row in self.pending.values()]
        building += [parent for request, parent in assignments if parent and request.actor == track.name]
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
            if self.cfg.recon and self.analysis is None:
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
        eligible = []
        for t in self.tracks.values():
            if not t.busy and t.round < self.cfg.rounds and self.schedule.runs(t):
                if (
                    self.cfg.schedule == "rounds"
                    and t.round - self.schedule.offset in self.schedule.times
                    and t.round - self.schedule.offset not in self.schedule.consumed
                ):
                    continue
                eligible.append(t)
        ordered = (
            self.adaptive.order(eligible, self.tracks)
            if self.adaptive is not None
            else sorted(eligible, key=lambda t: (t.round, t.name))
        )
        ready = []
        for t in ordered:
            if self.cfg.exchange == "orchestrator" and self.waits(t):
                role = "receiver"
            elif self.adaptive is not None and self.adaptive.should_redirect(t):
                role = "redirect"
            else:
                role = "worker"
            ready.append((role, t.name))
        return ready

    def waits(self, track):
        """Whether a batch of offers is due. A track takes at most one before each round."""
        busy_branch = self.adaptive is not None and self.adaptive.in_speculative(track.name)
        return bool(track.queue) and not track.served and track.pair is None and not busy_branch

    def take(self, track):
        time, batch = track.queue.pop(0)
        track.served = True
        self.offer_slots += len(batch)
        return time, batch

    def decided(self, track, round, time, status, rows, reason=None, limited=False):
        self.adoptions += sum(row["action"] == "adopt" for row in rows)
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
        parent = ref = batch = node = time = exchange = None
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
                batch = self.adaptive.frontier(t, open_to)
                lines = {family(self.candidates, c) for c in batch.values()}
                self.claims[call] = actor, lines, set()
                request = context.redirect(
                    t, batch, self.metric, self.tracks, self.adaptive.ideas, self.analysis
                )
            else:
                if self.cfg.exchange != "orchestrator" and self.waits(t):
                    # A rule needs no model call, so it is applied as the round starts.
                    due, offers = self.take(t)
                    before_best = t.best.id
                    response = rule(self.cfg.exchange, t, offers, self.metric)
                    status = decide(t, offers, response, self.metric)
                    t.judged |= {offer.artifact for offer in offers.values()}
                    if self.adaptive is not None and t.best.id != before_best:
                        self.adaptive.note_adoption(t)
                    self.decided(t, t.round + 1, due, status, response["decisions"])
                    exchange = dict(milestone=due, status=status, **response)
                request, parent, ref, _ = self.worker.assignment(
                    t, self.candidates, adaptive=self.adaptive, analysis=self.analysis
                )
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
            parent=parent and parent.id,
            reference=ref and ref.id,
            began=began,
            milestone=time,
            exchange=exchange,
            reservation=self.cfg.reserve,
            evaluations=1 if role == "worker" else 0,
        )

    def retry(self, call, began=0):
        """Another try of a held assignment. It is a call in flight again."""
        assignment = self.held.pop(call)
        self.active[call] = assignment
        request = assignment[0]
        return dict(role=request.role, actor=request.actor, round=request.round, began=began)

    def charge(self, call, request, reply):
        role = request.role
        charge = self.budget.charge(
            role, reply.turns, reply.duration, key=call, refused=reply.refused, simulated=not self.cfg.live
        )
        self.calls[role] += 1
        if request.actor in self.tracks:
            self.tracks[request.actor].spent += charge["tokens"]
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

    def proposal(self, request, parent, result):
        """The candidate a worker left behind, or the exact reason there is none to evaluate."""
        if result.artifact is None:
            missing = result.artifact_error or "no artifact was collected"
            return None, f"{result.error}, and {missing}" if result.error else missing
        if result.error and result.artifact == parent.artifact:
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
        if fault and self.fail(call, role, fault, result.error or fault) and not result.export:
            # Keep the assignment. The round, the history and any combination or batch stay as they were.
            self.held[call] = (request, parent, ref, batch, node, time)
            # The assignment is still in flight, so a soft limit must not drop it.
            self.budget.active.add(call)
            effect.update(status=fault, reason=result.error or fault, held=True)
            return effect
        self.failures.pop(call, None)
        _, _, barred = self.claims.pop(call, (None, None, ()))
        if fault in ANSWERED:
            # The model answered, whatever the answer was worth.
            self.successes += 1
        failed = result.error or result.refused
        if role == "recon" and fault not in ("", "output") and result.export:
            effect.update(status="provider_error", reason=result.error or fault)
        elif role == "recon":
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
        elif role in DIRECTORS and fault not in ("", "output"):
            # The run ended during this call. That says nothing about the directions.
            effect.update(status="provider_error", reason=result.error or fault)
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
                self.adaptive.mark_redirected(track)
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
                self.adaptive.mark_redirected(track)
                effect.update(status="provider_error" if failed else "protocol_error", reason=str(problem))
            track.busy = False
        elif role == "receiver":
            track = self.tracks[actor]
            try:
                if failed:
                    raise ValueError(result.error or "the call was refused")
                effect["status"] = decide(track, batch, result.body, self.metric, CHOICES, barred)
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
            artifact, reason = self.proposal(request, parent, result)
            body = result.body if isinstance(result.body, dict) else {}
            # Either limit may have cut a good idea off halfway, so the adaptive method may continue it.
            cut_off = fault in ("timeout", "steps")
            if reason is None:
                eid = f"proposal-{call}"
                # A round that was cut off left no summary. The next one should know why.
                summary = text(body.get("summary")) or (result.error if cut_off else "")
                notes = summary, text(body.get("change"))
                self.pending[eid] = (artifact, request, parent, ref, notes, cut_off)
                effect.update(evaluation=eid, artifact=self.blob(artifact))
            elif kept := self.keep(call, None):
                # Nothing can be scored now, but an earlier version of this round was.
                effect.update(kept=kept.evaluation, artifact=self.blob(kept.artifact))
                effect["stop"] = self.record(
                    request,
                    parent,
                    ref,
                    kept.artifact,
                    kept.score,
                    kept.status,
                    remark(reason, "An earlier version of this round was kept."),
                    "",
                    kept.feedback,
                    kept.evaluation,
                    cut_off=cut_off,
                )
            else:
                # The reason becomes the attempt's summary, so the next round's worker reads it.
                status = "provider_error" if failed else "protocol_error"
                effect.update(status=status, reason=reason)
                effect["stop"] = self.record(
                    request, parent, ref, None, None, status, reason, "", [], None, cut_off=cut_off
                )
        return effect

    def record(self, req, parent, ref, code, score, status, summary, change, feedback, eid, cut_off=False):
        t = self.tracks[req.actor]
        t.busy = False
        cid = f"{req.actor}:{req.round}"
        # A round that goes on with an unfinished branch has to beat the track's best, not the branch.
        base = t.best if better(self.metric, t.best.score, parent.score) else parent
        cost, t.cost = t.cost, 0
        candidate = Candidate(
            cid,
            code or "",
            score,
            req.actor,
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
        )
        self.candidates[cid] = candidate
        if ref is not None:
            t.combined.append(
                dict(
                    note=req.files["reference/note.md"],
                    start_score=parent.score,
                    score=score,
                    status=status,
                    improved=better(self.metric, score, parent.score),
                )
            )
        local = t.record(candidate, self.metric)
        global_gain = better(self.metric, score, self.best.score if self.best else None)
        worth = None
        if self.adaptive is not None:
            worth = self.adaptive.record_attempt(
                t, candidate, parent, ref, base, cost, local, global_gain, cut_off=cut_off
            )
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
            export=t.best.id if t.best.score is not None else None,
            attempt=row,
            triggered=self.cross(),
        )

    def draft(self, call, entry):
        """Score a version that a worker saved during its round. Only the best one is remembered."""
        assignment = self.active.get(call) or self.held.get(call)
        if assignment is None or assignment[0].role != "worker":
            raise ValueError("a draft needs an unfinished worker call")
        row = self.drafts.setdefault(call, dict(count=0, new=set(), best=None))
        effect, data = self.account(self.next_draft(call), entry, entry["artifact"])
        row["count"] += 1
        self.drafts_scored += 1
        if entry["charge"]:
            row["new"].add(entry["key"])
        score, best = data["score"], row["best"]
        gain = False
        if better(self.metric, score, best and best.score):
            row["best"] = Draft(entry["artifact"], score, data["status"], data["feedback"], entry["id"])
            gain = better(self.metric, score, assignment[1].score)
        return dict(effect, call=call, artifact=self.blob(entry["artifact"]), gain=gain)

    def next_draft(self, call):
        return f"draft-{call}-{self.drafts[call]['count'] + 1 if call in self.drafts else 1}"

    def keep(self, call, score):
        """The best draft of a round that has ended, when it beats the version the round ended with."""
        best = self.drafts.pop(call, {}).get("best")
        if best is None or not better(self.metric, best.score, score):
            return None
        self.drafts_kept += 1
        return best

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
            or entry["charge"] not in (0, len(instances))
        ):
            raise ValueError("evaluation identity or charge mismatch")
        self.evaluations[eid] = entry
        self.eval_ids.add(eid)
        self.instance_evaluations += entry["charge"]
        if self.instance_evaluations > self.cfg.evaluations:
            raise ValueError("evaluation limit exceeded")
        self.cache_hits += int(entry["hit"])
        data = entry["result"]
        if data["status"] == "tampered":
            self.tampered = True
            self.error = "evaluator"
        if not entry["hit"] and not entry["charge"] and not self.tampered:
            self.error = "evaluations"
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
            if self.tracks or self.next_node() is not None or (self.cfg.recon and self.analysis is None):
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
            artifact, req, parent, ref, notes, cut_off = self.pending.pop(eid)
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
            call = eid.removeprefix("proposal-")
            # A last version that was already scored as a draft of its own round is still a new proposal.
            if entry["charge"] or entry["key"] in self.drafts.get(call, {}).get("new", ()):
                self.unique.add(entry["key"])
            if kept := self.keep(call, score):
                ended = f"scored {score}" if score is not None else f"failed ({status})"
                added = f"The last version {ended}. An earlier one of this round scored better and was kept."
                notes = remark(notes[0], added), notes[1]
                artifact, score, status = kept.artifact, kept.score, kept.status
                feedback, eid = kept.feedback, kept.evaluation
                effect.update(kept=eid, artifact=self.blob(artifact))
            effect["stop"] = self.record(
                req,
                parent,
                ref,
                artifact,
                score,
                status,
                *notes,
                feedback,
                eid,
                cut_off=cut_off,
            )
        return effect

    def ending(self, paused):
        """Why the segment ends. This is the only place that decides it.

        A held assignment is unfinished work, so a segment that has one can only pause. Resume
        finishes the assignment, and the run then ends with the reason that applies.
        """
        if self.held:
            return "paused"
        return self.error or self.budget.stop or ("paused" if paused else "rounds")

    def boundary(self, paused, elapsed, intact=True):
        if self.active or self.pending:
            raise ValueError("incomplete wake")
        if elapsed < self.budget.elapsed or not isfinite(elapsed):
            raise ValueError("invalid clock")
        self.budget.elapsed = elapsed
        if not intact:
            # Only a changed evaluator invalidates results.
            self.tampered = True
            self.error = "evaluator"
        self.stop = self.ending(paused)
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
        if fork and self.cfg.method == "fork-flush":
            raise ValueError("a fork-flush run schedules its own forks and cannot be forked")
        if diff & {"k", "depth", "seed", "live", "profile_name", "method", "directions", "harness", "recon"}:
            raise ValueError("incompatible search identity")
        if provider is not None and provider != self.provider:
            diff.add("provider")
        if runtime is not None and runtime != self.runtime:
            diff.add("runtime")
        if not fork and diff and not (isinstance(approval, str) and approval.strip()):
            raise ValueError("identity change requires explicit approval")
        if self.active or self.pending or not self.stop or (self.finished and not fork):
            raise ValueError("dirty or completed run")
        if not fork and diff & {"tokens", "cost", "evaluations", "prices", "wall", "rounds"}:
            raise ValueError("use fork for a different budget or round count")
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
        if self.adaptive is not None:
            self.adaptive.cfg = cfg
            if fork:
                self.adaptive.reset_for_fork()
        if fork or diff & {"schedule", "levels"}:
            self.schedule = self.scheduler()
            self.schedule.offset = min((t.round for t in self.tracks.values()), default=0)
            for t in self.tracks.values():
                t.queue.clear()
        self.stop = None
        self.finished = False
        return dict(changes=sorted(diff), approval=approval, offset=self.schedule.offset)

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
        out = dict(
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
            drafts=dict(scored=self.drafts_scored, kept=self.drafts_kept),
            unique_evaluated_proposals=len(self.unique),
            tokens_per_unique_proposal=self.budget.tokens / len(self.unique) if self.unique else None,
            offer_slots=self.offer_slots,
            adoptions=self.adoptions,
            repeated_offers=self.repeated_offers,
            failed_attempts=sum(x["score"] is None for x in self.trace),
            tool_events=self.tools,
            access_audit=self.access,
            evaluator_tampered=self.tampered,
            evaluation=self.header["evaluation"],
            unserved={t.name: [time for time, _ in t.queue] for t in self.tracks.values() if t.queue},
        )
        if self.cfg.recon:
            out["analysis"] = self.analysis
        if self.cfg.method == "adaptive":
            out["redirections"] = self.redirections
        return out
