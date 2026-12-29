"""The state machine shared by execution and read-only replay."""

from dataclasses import asdict
from math import isfinite

from ..config import Config
from ..evaluation.evaluator import evaluation_key
from ..evaluation.task import Task
from ..orchestration.search import Candidate, Schedule, Track, Tree, better, decide
from ..providers.base import INFRA, Reply
from ..serialization import digest
from ..workers.protocol import directions, text
from ..workers.worker import Context, Worker
from . import access
from .accounting import Budget

ROLES = ("root", "group", "worker", "receiver")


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
        self.schedule = Schedule(self.tree, self.metric)
        self.worker = worker or Worker(Context(self.task))
        self.directions = {}
        self.tracks = {}
        self.active = {}
        self.held = {}
        self.pending = {}
        self.candidates = {}
        self.best = None
        self.trace = []
        self.decisions = []
        self.events = []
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
        self.adoptions = self.refused = self.overruns = 0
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
            snapshot = {}
            for name, batch in event["batches"].items():
                if batch:
                    self.tracks[name].queue.append((time, batch))
                snapshot[name] = {slot: c.id for slot, c in batch.items()}
            self.events.append(time)
            triggered.append(dict(time=time, batches=snapshot))
        return triggered

    def next_node(self):
        return next((node for node in self.tree.nodes if node + (0,) not in self.directions), None)

    def ready(self):
        if self.budget.stop or self.error:
            return []
        if not self.tracks:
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
        for t in sorted(self.tracks.values(), key=lambda t: (t.round, t.name)):
            if not t.busy and t.round < self.cfg.rounds:
                if (
                    self.cfg.schedule == "rounds"
                    and t.round - self.schedule.offset in self.schedule.times
                    and t.round - self.schedule.offset not in self.schedule.consumed
                ):
                    continue
                role = "receiver" if t.queue and not t.served and t.pair is None else "worker"
                ready.append((role, t.name))
        return ready

    def start(self, call, role, actor, began=0):
        if (role, actor) not in self.ready() or not self.budget.admit(call):
            raise ValueError("invalid assignment admission")
        context = self.worker.context
        parent = ref = batch = node = time = None
        if role in ("root", "group"):
            node = self.next_node()
            request = context.split(role, actor, self.cfg.k, self.directions[node] if node else None)
        else:
            t = self.tracks[actor]
            if role == "receiver":
                time, batch = t.queue.pop(0)
                request = context.receiver(t, batch, self.metric)
                t.served = True
                self.offer_slots += len(batch)
            else:
                request, parent, ref, _ = self.worker.assignment(t)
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
            allowance=self.cfg.assignment_tokens,
            reservation=self.cfg.reserve,
            evaluations=1 if role == "worker" else 0,
        )

    def charge(self, call, request, reply):
        role = request.role
        charge = self.budget.charge(
            role, reply.turns, reply.duration, key=call, refused=reply.refused, simulated=not self.cfg.live
        )
        self.calls[role] += 1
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
        if result.refused and not result.export:
            return None, result.error or "the call was refused"
        if result.artifact is None:
            return None, result.artifact_error or result.error or "no artifact was collected"
        if result.error and result.artifact == parent.artifact:
            return None, f"{result.error}, and {request.artifact} was left unchanged"
        if not self.task.fits(result.artifact):
            size = len(result.artifact.encode())
            return (
                None,
                f"{request.artifact} is {size} bytes, over the task's limit of {self.task.artifact_bytes}",
            )
        return result.artifact, None

    def reply(self, call, response, elapsed):
        held = self.held.pop(call, None)
        request, parent, ref, batch, node, time = held or self.active.pop(call)
        result = Reply(**response)
        if elapsed < self.budget.elapsed or not isfinite(elapsed):
            raise ValueError("invalid clock")
        self.budget.elapsed = elapsed
        charge = self.charge(call, request, result)
        self.observe(call, request, result)
        role, actor = request.role, request.actor
        effect = dict(charge=charge, triggered=self.cross(), status="ok")
        fault = result.fault
        if not fault and (result.error or result.refused):
            fault = (
                "interrupted" if result.refused or result.error in ("interrupted", "cancelled") else "output"
            )
        if fault in INFRA and not result.export:
            # Keep the assignment. The round, the history and any combination or batch stay as they were.
            self.held[call] = (request, parent, ref, batch, node, time)
            if role in ("worker", "receiver"):
                self.tracks[actor].busy = True
            # The assignment is still in flight, so a soft limit must not drop it.
            self.budget.active.add(call)
            effect.update(status=fault, reason=result.error or fault, held=True)
            return effect
        failed = result.error or result.refused
        if role in ("root", "group"):
            try:
                if failed:
                    raise ValueError(result.error or "the call was refused")
                rows = directions(result.body, self.cfg.k)
                self.directions.update({node + (i,): row for i, row in enumerate(rows)})
                effect["directions"] = rows
            except ValueError as problem:
                effect.update(status="provider_error" if failed else "protocol_error", reason=str(problem))
                self.error = self.error or "invalid_direction"
        elif role == "receiver":
            track = self.tracks[actor]
            try:
                if failed:
                    raise ValueError(result.error or "the call was refused")
                effect["status"] = decide(track, batch, result.body, self.metric)
                self.adoptions += sum(row["action"] == "adopt" for row in result.body["decisions"])
            except ValueError as problem:
                effect.update(status="provider_error" if failed else "protocol_error", reason=str(problem))
            track.busy = False
            applied = effect["status"] in ("combine", "applied", "redundant")
            self.decisions.append(
                dict(
                    track=actor,
                    round=request.round,
                    time=time,
                    status=effect["status"],
                    reason=effect.get("reason"),
                    actions=result.body["decisions"] if applied else [],
                )
            )
        else:
            artifact, reason = self.proposal(request, parent, result)
            body = result.body if isinstance(result.body, dict) else {}
            if reason is None:
                eid = f"proposal-{call}"
                notes = text(body.get("summary")), text(body.get("change"))
                self.pending[eid] = (artifact, request, parent, ref, notes, charge["tokens"])
                effect.update(evaluation=eid, artifact=self.blob(artifact))
            else:
                # The reason becomes the attempt's summary, so the next round's worker reads it.
                status = "provider_error" if failed else "protocol_error"
                effect.update(status=status, reason=reason)
                effect["stop"] = self.record(
                    request, parent, ref, None, None, status, reason, "", [], None, charge["tokens"]
                )
        return effect

    def record(self, req, parent, ref, code, score, status, summary, change, feedback, eid, tokens):
        t = self.tracks[req.actor]
        t.busy = False
        cid = f"{req.actor}:{req.round}"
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
        )
        self.candidates[cid] = candidate
        local = t.record(candidate, self.metric)
        global_gain = better(self.metric, score, self.best.score if self.best else None)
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
            tokens=self.budget.tokens,
            best=self.best and self.best.score,
        )
        row["global"] = global_gain
        self.trace.append(row)
        over = self.cfg.assignment_tokens is not None and tokens > self.cfg.assignment_tokens
        self.overruns += int(over)
        return dict(
            reason="allowance" if over else status,
            export=t.best.id if t.best.score is not None else None,
            attempt=row,
            triggered=self.cross(),
        )

    def settle(self, eid, entry):
        if eid in self.evaluations or entry["id"] != eid:
            raise ValueError("repeated evaluation")
        if eid == "initial":
            if self.tracks or self.next_node() is not None:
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
            artifact, req, parent, ref, notes, tokens = self.pending.pop(eid)
        final = eid.startswith("final-")
        split = "heldout" if final and self.task.heldout else "training"
        instances = self.task.instances(split)
        repeat = (self.segment - 1) * self.task.repeats + len(self.final) if final else None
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
        status, score, feedback = data["status"], data["score"], data["feedback"]
        if status == "tampered":
            self.tampered = True
            self.error = "evaluator"
        if not entry["hit"] and not entry["charge"] and not self.tampered:
            self.error = "evaluations"
        effect = dict(
            evaluation=eid,
            hit=entry["hit"],
            charge=entry["charge"],
            score=score,
            status=status,
            feedback=self.blob(feedback),
        )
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
                direction = self.directions[path] if path else {}
                self.tracks[name] = Track(name, direction, c)
            effect["triggered"] = self.cross()
        else:
            if entry["charge"]:
                self.unique.add(key)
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
                tokens,
            )
        return effect

    def operation(self, actor, op, target, message, wake):
        owns = any(k == wake and r.actor == actor for k, (r, *_) in self.active.items())
        allowed = owns and actor == target and op in ("wait", "message", "stop") and not self.budget.stop
        if not allowed:
            self.refused += 1
        return dict(
            allowed=allowed,
            wake=wake,
            actor=actor,
            track=target,
            operation=op,
            message=self.blob(message) if allowed and op == "message" else None,
        )

    def boundary(self, reason, elapsed):
        if self.active or self.pending or (self.held and reason != "paused"):
            raise ValueError("incomplete wake")
        if elapsed < self.budget.elapsed or not isfinite(elapsed):
            raise ValueError("invalid clock")
        self.budget.elapsed = elapsed
        # Only a changed evaluator invalidates results.
        self.tampered = self.tampered or reason == "evaluator"
        self.stop = reason
        self.finished = reason != "paused"
        # The access audit is observational. Its findings are reported and change nothing else.
        findings = access.audit(self.commands, self.task.toolchain)
        self.commands = []
        self.access += findings
        return dict(
            reason=reason,
            winner=self.best.id if self.best and not self.tampered else None,
            unserved={t.name: [m for m, _ in t.queue] for t in self.tracks.values() if t.queue},
            access=findings,
        )

    def reconfigure(self, config, approval, fork=False, provider=None, runtime=None):
        cfg = Config(**config)
        old = self.cfg.record()
        diff = {k for k, v in cfg.record().items() if old[k] != v}
        if diff & {"k", "depth", "seed", "live", "profile_name"}:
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
            self.events = []
            self.final = []
        self.cfg = cfg
        if provider is not None:
            self.provider = provider
        if runtime is not None:
            self.runtime = runtime
        self.tree = Tree(cfg)
        self.budget.cfg = cfg
        if fork or diff & {"schedule", "levels"}:
            self.schedule = Schedule(self.tree, self.metric)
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
        return dict(
            stop=self.stop,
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
            adoptions=self.adoptions,
            refused_operations=self.refused,
            assignment_overruns=self.overruns,
            failed_attempts=sum(x["score"] is None for x in self.trace),
            tool_events=self.tools,
            access_audit=self.access,
            evaluator_tampered=self.tampered,
            evaluation=self.header["evaluation"],
            unserved={t.name: [time for time, _ in t.queue] for t in self.tracks.values() if t.queue},
        )
