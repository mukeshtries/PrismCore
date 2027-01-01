"""Builds the stage files of a run from its event log, blobs and trace.

`Log` walks the event log once and keeps the records. Each stage is a view of those records. The
files are a pure function of the run directory, so building them again gives the same content.
A value that was not recorded is null. A zero is always a measured zero.
"""

import os
from collections import Counter
from contextlib import nullcontext
from functools import lru_cache
from itertools import combinations, product
from pathlib import Path

from .serialization import digest, encode
from .storage import Store
from .trace import read

FOLDER = "prismtrace"
APPLIED = ("applied", "combine", "redundant")


def better(metric, a, b):
    if a is None:
        return False
    return b is None or (a < b if metric == "min" else a > b)


def difference(a, b):
    return None if a is None or b is None else a - b


def spread(scores):
    """The noise of repeated scores of one candidate, or None when fewer than two were scored."""
    known = [score for score in scores if score is not None]
    return dict(repeats=len(known), spread=max(known) - min(known)) if len(known) > 1 else None


def reported(turns, name):
    """A usage count summed over the turns of a try, or None unless every turn reported it."""
    counts = []
    for turn in turns:
        turn = turn if isinstance(turn, dict) else {}
        # Every turn reads a prompt, so one that counts no input reported no usage at all.
        value = turn.get(name) if turn.get("input") else None
        counts.append(value if type(value) is int and value >= 0 else None)
    return sum(counts) if counts and None not in counts else None


def model_calls(reply):
    """The usage of each model call in a try, in order, or None when only totals were reported.

    An agent CLI makes many model calls in one try. A call that was cut off has no usage of its own.
    """
    names = dict(
        input="input", cached_input="cached_input_subset", output="output", thinking="reasoning_subset"
    )
    turns = [turn for turn in reply["turns"] if isinstance(turn, dict) and turn.get("model_call")]
    return [{name: turn.get(key) for name, key in names.items()} for turn in turns] or None


class Log:
    """The records of one run, in log order."""

    def __init__(self, run):
        self.store = Store(run)
        self.text = lru_cache(maxsize=64)(self.text)
        rows = self.store.read()
        if not rows or rows[0][0] != "manifest":
            raise ValueError("missing manifest")
        self.header = rows[0][1]
        self.task, config = self.header["task"], self.header["config"]
        self.metric = self.task["metric"]
        self.length, self.stop = len(rows), None
        self.paths = {
            ".".join(str(n + 1) for n in path) or "solo": path
            for path in product(range(config["k"]), repeat=config["depth"])
        }
        self.segment, self.tokens = 1, 0
        self.best = None  # The best score of the run so far.
        self.directions = {}
        self.candidates = {}
        self.holds = {}  # Per track: the id of its best candidate.
        self.rounds = dict.fromkeys(self.paths, 0)
        self.idle = dict.fromkeys(self.paths, 0)  # Attempts in a row without a local gain.
        self.tries, self.calls = Counter(), {}
        self.attempts, self.behaviour, self.selections = [], [], []
        self.uses = Counter()  # Per track and parent: the assignments so far.
        self.seen = {}  # Per artifact: the first candidate that had it.
        self.offers, self.exchanges, self.unserved = {}, [], []
        self.offered = {track: set() for track in self.paths}  # The artifacts each track was offered.
        self.snapshots, self.evaluations, self.charges, self.finals = [], [], [], []
        self.load_trace(run)
        for op, row in rows[1:]:
            getattr(self, op)(row["args"], row["effect"])
        for call in self.calls.values():
            if call["open"]:
                # The log ends during this try, so nothing is known about how it went.
                self.behave(call, None)

    def load_trace(self, run):
        self.traced, self.versions, self.last, self.scoring = set(), {}, {}, {}
        for op, row in read(run) or ():
            if op in ("scoring", "scored"):
                self.scoring.setdefault(row["evaluation"], {})[op] = row["time"]
                continue
            key = row["call"], row["try"]
            if op == "begin":
                self.traced.add(key)
            elif op == "version":
                self.versions.setdefault(key, []).append(row)
            elif op == "final":
                self.last[key] = row

    def text(self, key):
        """The lines of a stored artifact, counted. Line order is not compared."""
        value = self.task["initial"] if key == self.initial else self.store.get(key)
        return Counter(value.splitlines())

    @property
    def initial(self):
        return digest(self.task["initial"])

    def compare(self, a, b):
        """Lines of b that a lacks, lines of a that b lacks, and the share of lines in common."""
        old, new = self.text(a), self.text(b)
        total, common = old.total() + new.total(), (old & new).total()
        share = 2 * common / total if total else 1.0
        return (new - old).total(), (old - new).total(), share

    def score(self, candidate):
        return self.candidates[candidate]["score"] if candidate in self.candidates else None

    # One method per event of the log.

    def start(self, args, effect):
        call = args["call"]
        self.tries[call] += 1
        self.calls[call] = now = dict(
            call=call,
            number=self.tries[call],
            role=effect["role"],
            actor=effect["actor"],
            round=effect["round"],
            began=args.get("began") or effect.get("began") or None,
            parent=effect["parent"],
            reference=effect["reference"],
            milestone=effect["milestone"],
            open=True,
        )
        if effect.get("exchange"):
            taken = effect["exchange"]
            self.receive(now, taken["milestone"], taken["status"], taken["decisions"])
        if now["role"] == "worker":
            track = now["actor"]
            self.uses[track, now["parent"]] += 1
            self.selections.append(
                dict(
                    track=track,
                    round=now["round"],
                    call=call,
                    tokens=self.tokens,
                    parent=now["parent"],
                    parent_score=self.score(now["parent"]),
                    reference=now["reference"],
                    reference_score=self.score(now["reference"]),
                    attempts_on_parent=self.uses[track, now["parent"]],
                    rounds_since_improvement=self.idle[track],
                )
            )

    def retry(self, args, effect):
        call = args["call"]
        self.tries[call] += 1
        began = args.get("began") or effect.get("began") or None
        self.calls[call] = dict(self.calls[call], number=self.tries[call], began=began, open=True)

    def reply(self, args, effect):
        call, response = self.calls[args["call"]], self.store.get(args["response"])
        call["open"] = False
        self.tokens = effect["charge"]["cumulative"]
        self.charge(call, effect, response)
        # The run offers its milestones before it applies this reply.
        self.cross(effect["triggered"], call)
        if call["role"] == "worker":
            self.behave(call, response)
        if effect.get("held"):
            return
        if effect.get("directions"):
            node = () if call["role"] == "root" else tuple(int(n) - 1 for n in call["actor"].split("."))
            self.directions |= {node + (n,): row for n, row in enumerate(effect["directions"])}
        if call["role"] == "receiver":
            body = response["body"] if effect["status"] in APPLIED else None
            self.receive(call, call["milestone"], effect["status"], body["decisions"] if body else [])
        if effect.get("evaluation"):
            call["artifact"] = effect["artifact"]
        if effect.get("stop"):
            self.attempt(call, effect["stop"], None, None, None)

    def settle(self, args, effect):
        eid, score = effect["evaluation"], effect["score"]
        call = self.calls[eid.removeprefix("proposal-")] if eid.startswith("proposal-") else None
        rows = self.store.get(effect["feedback"])
        times = self.scoring.get(eid, {})
        track, number = (call["actor"], call["round"]) if call else (None, None)
        self.evaluations.append(
            dict(
                evaluation=eid,
                track=track,
                round=number,
                call=call and call["call"],
                tokens=self.tokens,
                split="heldout" if eid.startswith("final-") and self.task["heldout"] else "training",
                status=effect["status"],
                score=score,
                cache_hit=effect["hit"],
                instances_charged=effect["charge"],
                instances=[dict(status=row["status"], score=row["score"]) for row in rows],
                started=times.get("scoring"),
                ended=times.get("scored"),
                seconds=difference(times.get("scored"), times.get("scoring")),
            )
        )
        if eid.startswith("final-"):
            self.finals.append(score)
        elif call:
            self.attempt(call, effect["stop"], call["artifact"], eid, effect["hit"])
        else:
            self.candidates["initial"] = dict(score=score, artifact=self.initial, author="initial")
            self.seen[self.initial] = "initial"
            self.best = score
            self.holds = dict.fromkeys(self.paths, "initial")
            self.cross(effect["triggered"], None)

    def boundary(self, args, effect):
        self.stop = effect["reason"]
        self.unserved = [
            dict(track=track, milestone=time, slot=slot, offer=offer, offer_score=self.score(offer))
            for track, times in effect["unserved"].items()
            for time in times
            for slot, offer in sorted(self.offers[track, time].items())
        ]

    def reconfigure(self, args, effect):
        self.stop = None
        if args.get("fork"):
            # A fork starts a fresh budget. Its tokens count from zero again.
            self.segment += 1
            self.tokens, self.finals = 0, []

    # What those events have in common.

    def cross(self, triggered, call):
        for event in triggered:
            for track, batch in event["batches"].items():
                self.offers[track, event["time"]] = batch
            if event.get("forked"):
                # Fork-and-Flush: every branch goes on from the leader's state.
                self.holds = dict.fromkeys(self.holds, self.holds[event["forked"]])
            self.snapshots.append(
                dict(
                    milestone=event["time"],
                    tokens=self.tokens,
                    call=call and call["call"],
                    holds=dict(self.holds),
                    rounds=dict(self.rounds),
                )
            )

    def charge(self, call, effect, reply):
        spent = effect["charge"]
        self.charges.append(
            dict(
                track=call["actor"] if call["actor"] in self.paths else None,
                actor=call["actor"],
                role=call["role"],
                round=call["round"],
                call=call["call"],
                segment=self.segment,
                tokens=self.tokens,
                charged=spent["tokens"],
                reported=spent["reported"],
                estimated=spent["estimated"],
                simulated=spent["simulated"],
                cost=spent["cost"],
                model_calls=model_calls(reply),
                best=self.best,
            )
            | {"try": call["number"]}
        )

    def behave(self, call, reply):
        key = call["call"], call["number"]
        traced = key in self.traced
        rows = self.versions.get(key, [])
        final = self.last.get(key)
        # Without a workspace the provider returned no transcript, so no command count is known.
        events = reply["events"] if reply and reply["workspace"] else None
        fault = reply["fault"] if reply else None
        commands = tools = None
        if events is not None:
            events = [event for event in events if isinstance(event, dict)]
            tools = dict(Counter(str(event.get("type")) for event in events))
            commands = [
                dict(command=event.get("command"), exit_code=event.get("exit_code"))
                for event in events
                if event.get("type") == "command_execution"
            ]
        turns = reply["turns"] if reply else []
        kinds = Counter(row["kind"] for row in rows)
        self.behaviour.append(
            dict(
                track=call["actor"],
                round=call["round"],
                call=call["call"],
                tokens=self.tokens if reply else None,
                began=call["began"],
                seconds=reply and reply["duration"],
                input_tokens=reported(turns, "input"),
                thinking_tokens=reported(turns, "reasoning_subset"),
                completed=None if reply is None else not fault,
                fault=fault or None,
                timed_out=None if reply is None else fault == "timeout",
                interrupted=None if reply is None else fault == "interrupted",
                command_count=None if commands is None else len(commands),
                commands=commands,
                tool_events=tools,
                version_counts={k: kinds[k] for k in ("candidate", "scratch", "given")} if traced else None,
                versions=[
                    {k: row[k] for k in ("path", "kind", "state", "content", "bytes", "time", "tokens")}
                    for row in rows
                ]
                if traced
                else None,
                final_candidate=final and final["candidate"],
                final_files=final and final["files"],
            )
            | {"try": call["number"]}
        )

    def receive(self, call, time, status, rows):
        """One batch of offers, decided by the track's orchestrator or by a rule."""
        track = call["actor"]
        path = self.paths[track]

        def order(slot):
            # The order in which the run built the batch: nearest level first, then by index.
            other = self.paths[slot]
            shared = next((n for n, (a, b) in enumerate(zip(path, other)) if a != b), len(path))
            return len(path) - shared, other

        batch = self.offers[track, time]
        slots = sorted(batch, key=order)
        decisions = {}
        if status in APPLIED:
            decisions = {row["slot"]: row for row in rows}
        actions = {slot: row["action"] for slot, row in decisions.items()}
        own = self.holds[track]
        for slot in slots:
            if actions.get(slot) == "adopt" and better(
                self.metric, self.score(batch[slot]), self.score(self.holds[track])
            ):
                self.holds[track] = batch[slot]
        for slot in slots:
            offer = batch[slot]
            artifact = self.candidates[offer]["artifact"]
            repeated = artifact in self.offered[track]
            self.offered[track].add(artifact)
            self.exchanges.append(
                dict(
                    track=track,
                    round=call["round"],
                    call=call["call"],
                    tokens=self.tokens,
                    milestone=time,
                    slot=slot,
                    status=status,
                    action=actions.get(slot),
                    reason=decisions.get(slot, {}).get("reason"),
                    note=decisions.get(slot, {}).get("note"),
                    own=own,
                    own_score=self.score(own),
                    offer=offer,
                    offer_author=self.candidates[offer]["author"],
                    offer_score=self.score(offer),
                    offered_before=repeated,
                    own_after=self.holds[track],
                    own_after_score=self.score(self.holds[track]),
                )
                | {"try": call["number"]}
            )

    def attempt(self, call, stop, artifact, eid, hit):
        row, track = stop["attempt"], call["actor"]
        parent, reference = row["parent"], row["reference"]
        added = removed = same = seen = first = None
        if artifact is not None:
            before = self.candidates[parent]["artifact"]
            if before is not None:
                added, removed, _ = self.compare(before, artifact)
                same = before == artifact
            first = self.seen.get(artifact)
            seen = first is not None
            self.seen.setdefault(artifact, row["id"])
        self.candidates[row["id"]] = dict(score=row["score"], artifact=artifact, author=track)
        change = difference(row["score"], self.score(parent))
        self.rounds[track] = call["round"]
        self.idle[track] = 0 if row["local"] else self.idle[track] + 1
        if row["local"]:
            self.holds[track] = row["id"]
        self.best = row["best"]
        tries = [(call["call"], n) for n in range(1, call["number"] + 1)]
        traced = [key for key in tries if key in self.traced]
        self.attempts.append(
            dict(
                id=row["id"],
                track=track,
                round=call["round"],
                call=call["call"],
                tokens=row["tokens"],
                parent=parent,
                parent_score=self.score(parent),
                reference=reference,
                reference_score=self.score(reference),
                status=row["status"],
                score=row["score"],
                score_change=change,
                improved_parent=None if change is None else better(self.metric, change, 0),
                improved_track=row["local"],
                improved_run=row["global"],
                track_best=self.holds[track],
                track_best_score=self.score(self.holds[track]),
                run_best_score=row["best"],
                lines_added=added,
                lines_removed=removed,
                same_as_parent=same,
                same_as_earlier=seen,
                earlier=first,
                evaluation=eid,
                cache_hit=hit,
                candidate_versions=sum(
                    v["kind"] == "candidate" for key in traced for v in self.versions.get(key, ())
                )
                if traced
                else None,
                charges=len(self.charges),
            )
            | {"try": call["number"]}
        )
        self.cross(stop["triggered"], call)


def public(row):
    return {name: value for name, value in row.items() if name != "charges"}


def directions(log):
    tracks = []
    for track, path in log.paths.items():
        rows = [row for row in log.attempts if row["track"] == track]
        gains = [row["round"] for row in rows if row["improved_track"]]
        tracks.append(
            dict(
                track=track,
                direction=log.directions.get(path),
                attempts=len(rows),
                improvements=len(gains),
                last_improved_round=gains[-1] if gains else None,
                initial_score=log.score("initial"),
                best=log.holds.get(track),
                best_score=log.score(log.holds.get(track)),
            )
        )
    names = "track", "round", "call", "try", "tokens", "status", "score", "track_best", "track_best_score"
    similarity = []
    for shot in log.snapshots:
        for a, b in combinations(shot["holds"], 2):
            ids = [shot["holds"][a], shot["holds"][b]]
            keys = [log.candidates[c]["artifact"] for c in ids]
            similarity.append(
                dict(
                    milestone=shot["milestone"],
                    tokens=shot["tokens"],
                    call=shot["call"],
                    tracks=[a, b],
                    rounds=[shot["rounds"][a], shot["rounds"][b]],
                    candidates=ids,
                    scores=[log.score(c) for c in ids],
                    identical=keys[0] == keys[1],
                    lines_in_common=log.compare(*keys)[2],
                )
            )
    return dict(
        tracks=tracks,
        records=[{name: row[name] for name in names} for row in log.attempts],
        similarity=similarity,
    )


def worker_rounds(log):
    return dict(initial_score=log.score("initial"), records=[public(row) for row in log.attempts])


def worker_behaviour(log):
    return dict(records=log.behaviour)


def parent_selection(log):
    parents = {}
    for row in log.selections:
        parents.setdefault((row["track"], row["parent"]), []).append(row["call"])
    results = {row["call"]: row for row in log.attempts}
    rows = []
    for (track, parent), calls in parents.items():
        done = [results[call] for call in calls if call in results]
        rows.append(
            dict(
                track=track,
                parent=parent,
                parent_score=log.score(parent),
                assignments=len(calls),
                attempts=len(done),
                scored=sum(row["score"] is not None for row in done),
                improved_parent=sum(bool(row["improved_parent"]) for row in done),
                improved_track=sum(row["improved_track"] for row in done),
            )
        )
    return dict(records=log.selections, parents=rows)


def exchanges(log):
    after = {(row["track"], row["round"]): row for row in log.attempts}
    records = []
    for row in log.exchanges:
        # The receiver of round n decides just before the worker of round n.
        following = after.get((row["track"], row["round"]))
        score = following and following["score"]
        combined = row["action"] == "combine" and row["status"] == "combine"
        records.append(
            row
            | dict(
                next=following and following["id"],
                next_call=following and following["call"],
                next_status=following and following["status"],
                next_score=score,
                next_improved_track=following and following["improved_track"],
                combine_change_from_own=difference(score, row["own_after_score"]) if combined else None,
                combine_change_from_offer=difference(score, row["offer_score"]) if combined else None,
            )
        )
    return dict(records=records, unserved=log.unserved)


def evaluator(log):
    rows = [row for row in log.evaluations if not row["evaluation"].startswith("final-")]
    instances = []
    for n in range(len(log.task["training"])):
        results = [row["instances"][n] for row in rows]
        scores = [result["score"] for result in results if result["score"] is not None]
        instances.append(
            dict(
                instance=n,
                evaluations=len(results),
                scored=len(scores),
                ok=sum(result["status"] == "ok" for result in results),
                lowest=min(scores, default=None),
                highest=max(scores, default=None),
                distinct_scores=len(set(scores)),
            )
        )
    return dict(
        noise=spread(log.finals), final_scores=log.finals, records=log.evaluations, instances=instances
    )


def budget(log):
    current = [row for row in log.charges if row["segment"] == log.segment]

    def total(rows):
        costs = [row["cost"] for row in rows]
        return dict(
            calls=len(rows),
            **{name: sum(row[name] for row in rows) for name in ("reported", "estimated", "simulated")},
            tokens=sum(row["charged"] for row in rows),
            cost=None if None in costs or not costs else sum(costs),
        )

    roles = sorted({row["role"] for row in current})
    gains = [row for row in log.attempts if row["improved_run"]]
    names = "id", "track", "round", "call", "try", "tokens", "score"
    return dict(
        segment=log.segment,
        total=total(current),
        roles={role: total([row for row in current if row["role"] == role]) for role in roles},
        tracks={
            track: total([row for row in current if row["track"] == track])
            | dict(
                roles={
                    role: total([r for r in current if r["track"] == track and r["role"] == role])
                    for role in ("worker", "receiver")
                },
                best_score=log.score(log.holds.get(track)),
            )
            for track in log.paths
        },
        improvements=[{name: row[name] for name in names} for row in gains],
        tokens_since_last_improvement=sum(row["charged"] for row in log.charges[gains[-1]["charges"] :])
        if gains
        else None,
        records=log.charges,
    )


STAGES = dict(
    directions=directions,
    worker_rounds=worker_rounds,
    worker_behaviour=worker_behaviour,
    parent_selection=parent_selection,
    exchanges=exchanges,
    evaluator=evaluator,
    budget=budget,
)


def write(run, guard=nullcontext):
    """Write every stage file of a run. With a guard, one that fails does not stop the others."""
    folder, written = Path(run) / FOLDER, []
    with guard():
        log = Log(run)
        folder.mkdir(mode=0o700, exist_ok=True)
        head = dict(run=log.header["run_id"], metric=log.metric, stop=log.stop, events=log.length)
        for name, build in STAGES.items():
            with guard():
                path = folder / f"{name}.json"
                partial = folder / f"{name}.json.tmp"
                partial.write_text(encode(dict(head, stage=name) | build(log)) + "\n")
                os.replace(partial, path)
                written.append(str(path))
    return written
