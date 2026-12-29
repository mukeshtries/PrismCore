"""The state machine shared by execution and read-only replay."""

from dataclasses import asdict
from math import isfinite

from .accounting import Budget
from .config import Config
from .provider import Reply
from .search import Candidate, Schedule, Track, Tree, better, decide
from .storage import digest
from .task import Task, evaluation_key
from .worker import Context, Worker, directions, line

ROLES = ("root", "group", "worker", "receiver")


def preview(cfg, measured=None):
    tree = Tree(cfg)
    count = len(tree.leaves)
    times = cfg.milestones()
    slots = {m: len(levels) * count * (cfg.k - 1) for m, levels in times.items()}
    calls = dict(
        root=int(bool(tree.nodes)),
        group=max(0, len(tree.nodes) - 1),
        worker=count * cfg.rounds,
        receiver=count * min(len(times), cfg.rounds - 1),
    )
    estimates = {}
    costs = {}
    for role, number in calls.items():
        if not number:
            continue
        row = (measured or {}).get(role)
        estimates[role] = round(number * row["tokens"] / row["calls"], 2) if row and row["calls"] else None
        if cfg.prices and row and row["calls"]:
            costs[role] = number * sum(cfg.prices[key] * row[key] for key in cfg.prices) / row["calls"]
    return dict(
        profile=cfg.profile_name,
        k=cfg.k,
        depth=cfg.depth,
        tracks=count,
        rounds=cfg.rounds,
        calls=calls,
        slots=slots,
        possible_exchange_batches=count * len(times),
        budget=dict(tokens=cfg.tokens, wall=cfg.wall, evaluations=cfg.evaluations, cost=cfg.cost),
        expected_tokens_by_role=estimates,
        expected_cost=sum(costs.values()) if cfg.prices and costs.keys() == estimates.keys() else "unknown",
        expected_tokens=sum(estimates.values()) if None not in estimates.values() else "unknown",
    )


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
        self.worker = worker or Worker(Context(self.cfg))
        self.directions = {}
        self.tracks = {}
        self.active = {}
        self.pending = {}
        self.candidates = {}
        self.best = None
        self.trace = []
        self.decisions = []
        self.events = []
        self.stop = None
        self.error = None
        self.context_bytes = 0
        self.inherited = None
        self.segment = 0
        self.evaluations = {}
        self.final = []
        self.finished = False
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
        self.violations = []
        self.segment += 1

    def blob(self, data):
        if self.replay:
            key = digest(data)
            if self.store.get(key) != data:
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
            if node is not None and not self.active:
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

    def start(self, call, role, actor):
        if (role, actor) not in self.ready() or not self.budget.admit(call):
            raise ValueError("invalid assignment admission")
        context = self.worker.context
        parent = ref = batch = node = time = None
        if role in ("root", "group"):
            node = self.next_node()
            view = {"task": self.task.public, "K": self.cfg.k}
            if node:
                view["direction"] = self.directions[node]
            request = context.request(role, actor, 0, view)
        else:
            t = self.tracks[actor]
            if role == "receiver":
                time, batch = t.queue[0]
                view = context.receiver(t, batch, self.metric, self.tree)
                request = context.request(role, actor, t.round + 1, view)
            else:
                request, parent, ref = self.worker.assignment(self.task.public, t)
        size = len(request.prompt.encode())
        if size > self.cfg.context_bytes:
            self.context_bytes = size
            self.error = "context"
            self.budget.active.remove(call)
            if ref:
                self.tracks[actor].pair = (parent, ref, request.view["note"])
            return dict(status="context", size=size)
        if role in ("worker", "receiver"):
            t.busy = True
            if batch:
                t.queue.pop(0)
                t.served = True
                self.offer_slots += len(batch)
        self.active[call] = (request, parent, ref, batch, node, time)
        return dict(
            status="started",
            view=self.blob(request.view),
            prompt=self.blob(request.prompt),
            role=role,
            actor=actor,
            round=request.round,
            parent=parent and parent.id,
            reference=ref and ref.id,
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

    def reply(self, call, response, elapsed):
        request, parent, ref, batch, node, time = self.active.pop(call)
        result = Reply(**response)
        if elapsed < self.budget.elapsed or not isfinite(elapsed):
            raise ValueError("invalid clock")
        self.budget.elapsed = elapsed
        charge = self.charge(call, request, result)
        role, actor = request.role, request.actor
        effect = dict(charge=charge, triggered=self.cross(), status="ok")
        if result.violation:
            self.violations.append(call)
            self.error = "isolation"
        try:
            if result.error or result.refused:
                raise ValueError("provider failed")
            if role in ("root", "group"):
                rows = directions(result.body, self.cfg.k)
                self.directions.update({node + (i,): row for i, row in enumerate(rows)})
                effect["directions"] = rows
            elif role == "receiver":
                track = self.tracks[actor]
                outcome = decide(track, batch, result.body, self.metric)
                self.adoptions += sum(row["action"] == "adopt" for row in result.body["decisions"])
                effect["status"] = outcome
            else:
                artifact = self.worker.apply(result.body, parent)
                if self.cfg.hard and self.budget.stop:
                    raise ValueError("hard limit")
                eid = f"proposal-{call}"
                self.pending[eid] = (artifact, request, parent, ref, result.body, charge["tokens"])
                effect.update(evaluation=eid, artifact=self.blob(artifact))
        except (ValueError, TypeError, KeyError, RecursionError):
            effect["status"] = "provider_error" if result.error or result.refused else "protocol_error"
            if role in ("root", "group"):
                self.error = self.error or "invalid_direction"
            elif role == "worker":
                effect["stop"] = self.record(
                    request,
                    parent,
                    ref,
                    None,
                    None,
                    effect["status"],
                    "Failed proposal",
                    "Check output format and edit base",
                    [],
                    None,
                    charge["tokens"],
                )
        if role == "receiver":
            track = self.tracks[actor]
            track.busy = False
            self.decisions.append(
                dict(
                    track=actor,
                    round=request.round,
                    time=time,
                    status=effect["status"],
                    actions=result.body["decisions"]
                    if effect["status"] in ("combine", "applied", "redundant")
                    else [],
                )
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
        over = tokens > self.cfg.assignment_tokens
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
            artifact, req, parent, ref, body, tokens = self.pending.pop(eid)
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
        if status == "isolation":
            self.violations.append(eid)
            self.error = "isolation"
        if not entry["hit"] and not entry["charge"] and not self.violations:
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
                direction = self.directions[path] if path else {"instruction": self.task.public}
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
                line(body["summary"]),
                line(body["change"]),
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
        if self.active or self.pending:
            raise ValueError("incomplete wake")
        if elapsed < self.budget.elapsed or not isfinite(elapsed):
            raise ValueError("invalid clock")
        self.budget.elapsed = elapsed
        if reason == "isolation" and not self.violations:
            self.violations.append("evaluator digest")
        self.stop = reason
        self.finished = reason != "paused"
        return dict(
            reason=reason,
            winner=self.best.id if self.best and not self.violations else None,
            unserved={t.name: [m for m, _ in t.queue] for t in self.tracks.values() if t.queue},
        )

    def reconfigure(self, config, approval, fork=False, provider=None, runtime=None):
        cfg = Config(**config)
        old = asdict(self.cfg)
        diff = {k for k, v in asdict(cfg).items() if old[k] != v}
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
        self.worker.context.cfg = cfg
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
        if self.best and not self.violations:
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
            context_bytes=self.context_bytes,
            violations=self.violations,
            unserved={t.name: [time for time, _ in t.queue] for t in self.tracks.values() if t.queue},
        )
