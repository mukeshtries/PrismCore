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
DETAIL_LIMIT = 400
MIN_OVERLAP_LINE = 16
COMMENT_PREFIXES = ("#", "//", "/*", "*")
IMPORT_PREFIXES = ("import ", "from ", "#include")


def better(metric, a, b):
    if a is None:
        return False
    return b is None or (a < b if metric == "min" else a > b)


def difference(a, b):
    return None if a is None or b is None else a - b


def clip(text, limit=DETAIL_LIMIT, from_end=False):
    """A one-line diagnostic string clipped to `limit` characters, or None when empty."""
    if not isinstance(text, str):
        return None
    cleaned = " ".join(text.split())
    if not cleaned:
        return None
    if len(cleaned) <= limit:
        return cleaned
    return "..." + cleaned[-(limit - 3) :] if from_end else cleaned[: limit - 3] + "..."


def meaningful_lines(text):
    """Non-trivial lines of an artifact, excluding comments, imports and short lines."""
    lines = set()
    for raw in text.splitlines():
        line = raw.strip()
        if len(line) < MIN_OVERLAP_LINE:
            continue
        if line.startswith(IMPORT_PREFIXES) or line.startswith(COMMENT_PREFIXES):
            continue
        lines.add(line)
    return lines


def feedback_detail(rows):
    """First non-ok instance failure detail from evaluator feedback, or None."""
    for row in rows:
        if not isinstance(row, dict) or row.get("status") == "ok":
            continue
        fb = row.get("feedback")
        if isinstance(fb, dict):
            for key in ("detail", "error", "message", "reason"):
                value = clip(fb.get(key))
                if value:
                    return value
        else:
            value = clip(fb)
            if value:
                return value
    return None


def classify_outcome(status, improved_run, improved_track, improved_parent, same, seen):
    """Normalized outcome label for one worker attempt."""
    if status != "ok":
        return status
    if improved_run:
        return "improved_run"
    if improved_track:
        return "improved_track"
    if improved_parent:
        return "improved_parent"
    if same:
        return "no_edit"
    if seen:
        return "duplicate"
    return "regressed"


def inspected_artifact(events, artifact):
    """Whether an agent inspected the task artifact by reading it or naming it in a command."""
    if events is None:
        return None
    if not artifact:
        return False
    for event in events:
        kind = event.get("type")
        if kind == "command_execution" and artifact in (event.get("command") or ""):
            return True
        if kind in ("read", "grep", "file_read") and (event.get("path") or "").endswith(artifact):
            return True
    return False


def command_diagnostics(events):
    """Extract command list, tool counts, failed command count and the last failed command."""
    if events is None:
        return None, None, None, None
    rows = [event for event in events if isinstance(event, dict)]
    tools = dict(Counter(str(event.get("type")) for event in rows))
    commands, failed, last_failed = [], 0, None
    for event in rows:
        if event.get("type") != "command_execution":
            continue
        cmd, code = event.get("command"), event.get("exit_code")
        commands.append(dict(command=cmd, exit_code=code))
        if type(code) is int and code != 0:
            failed += 1
            last_failed = dict(
                command=cmd, exit_code=code, output_tail=clip(event.get("output"), from_end=True)
            )
    return commands, tools, failed, last_failed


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
        self.raw_text = lru_cache(maxsize=64)(self.raw_text)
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
        self.redirections = []
        self.candidates = {}
        self.holds = {}  # Per track: the id of its best candidate.
        self.rounds = dict.fromkeys(self.paths, 0)
        self.idle = dict.fromkeys(self.paths, 0)  # Attempts in a row without a local gain.
        self.tries, self.calls = Counter(), {}
        self.attempts, self.behaviour, self.receiver_behaviour, self.selections = [], [], [], []
        self.steps, self.round_steps, self.round_calls = [], {}, {}
        self.last_behaviour = {}
        self.uses = Counter()  # Per track and parent: the assignments so far.
        self.seen = {}  # Per artifact: the first candidate that had it.
        self.offers, self.exchanges, self.unserved = {}, [], []
        self.triggers = {}  # Per exchange: the weak round or breakthrough that caused it, if one did.
        self.dropped = 0  # Offers the run left out because the track had seen them.
        self.offered = {track: set() for track in self.paths}  # The artifacts each track was offered.
        self.snapshots, self.evaluations, self.charges, self.finals = [], [], [], []
        self.eval_details, self.eval_hits = {}, {}
        self.load_trace(run)
        for op, row in rows[1:]:
            getattr(self, op)(row["args"], row["effect"])
        for call in self.calls.values():
            if call["open"]:
                # The log ends during this try, so nothing is known about how it went.
                if call["role"] == "worker":
                    self.behave(call, None)
                elif call["role"] == "receiver":
                    self.behave_receiver(call, None, None)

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

    def raw_text(self, key):
        return self.task["initial"] if key == self.initial else self.store.get(key)

    def text(self, key):
        """The lines of a stored artifact, counted. Line order is not compared."""
        return Counter(self.raw_text(key).splitlines())

    @property
    def initial(self):
        return digest(self.task["initial"])

    def compare(self, a, b):
        """Lines of b that a lacks, lines of a that b lacks, and the share of lines in common."""
        old, new = self.text(a), self.text(b)
        total, common = old.total() + new.total(), (old & new).total()
        share = 2 * common / total if total else 1.0
        return (new - old).total(), (old - new).total(), share

    def retention(self, parent_id, ref_id, child_id):
        """Reference-only meaningful lines retained in a combine child, and whether >= 3 were kept."""
        keys = [self.candidates.get(cid, {}).get("artifact") for cid in (parent_id, ref_id, child_id)]
        if any(key is None for key in keys):
            return None, None, None
        parent_lines, ref_lines, child_lines = (meaningful_lines(self.raw_text(key)) for key in keys)
        ref_only = ref_lines - parent_lines
        retained = ref_only & child_lines
        return len(ref_only), len(retained), len(retained) >= 3

    def score(self, candidate):
        return self.candidates[candidate]["score"] if candidate in self.candidates else None

    # One method per event of the log.

    def start(self, args, effect):
        call = args["call"]
        self.tries[call] += 1
        step = effect["step"]
        home = effect["home"]
        self.calls[call] = now = dict(
            call=call,
            number=self.tries[call],
            role=effect["role"],
            actor=effect["actor"],
            round=effect["round"],
            kind=effect["kind"],
            step=step,
            home=home,
            began=args.get("began") or effect.get("began") or None,
            parent=effect["parent"],
            reference=effect["reference"],
            milestone=effect["milestone"],
            open=True,
        )
        if now["role"] == "worker":
            self.round_calls.setdefault(home, []).append(call)
            if step == 1:
                track = now["actor"]
                self.uses[track, now["parent"]] += 1
                self.selections.append(
                    dict(
                        track=track,
                        round=now["round"],
                        kind=now["kind"],
                        call=home,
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

    def record_step(self, call, step_result, evaluation=None):
        kept = bool(step_result["kept"])
        row = dict(
            track=call["actor"],
            round=call["round"],
            kind=call["kind"],
            step=step_result["step"],
            call=call["call"],
            home=call["home"],
            score=step_result["score"],
            status=step_result["status"],
            kept=kept,
            decision="kept" if kept else "undone",
            error=clip(step_result.get("error")),
            evaluation=evaluation,
        )
        self.steps.append(row)
        self.round_steps.setdefault(call["home"], []).append(row)
        idx = self.last_behaviour.get(call["call"])
        if idx is not None:
            self.behaviour[idx]["score"] = row["score"]
            self.behaviour[idx]["kept"] = row["kept"]
            self.behaviour[idx]["decision"] = row["decision"]

    def reply(self, args, effect):
        call, response = self.calls[args["call"]], self.store.get(args["response"])
        call["open"] = False
        self.tokens = effect["charge"]["cumulative"]
        self.charge(call, effect, response)
        # The run offers its milestones before it applies this reply.
        self.cross(effect["triggered"], call)
        if call["role"] == "worker":
            self.behave(call, response)
        elif call["role"] == "receiver":
            self.behave_receiver(call, response, effect)
        if effect.get("held"):
            return
        if effect.get("directions"):
            node = () if call["role"] == "root" else tuple(int(n) - 1 for n in call["actor"].split("."))
            self.directions |= {node + (n,): row for n, row in enumerate(effect["directions"])}
        if effect.get("redirection"):
            entry = effect["redirection"]
            track = entry["track"]
            self.redirections.append(entry | dict(call=call["call"], tokens=self.tokens))
            if track in self.paths:
                self.directions[self.paths[track]] = entry["direction"]
            seed_id = entry.get("seed_id")
            if seed_id and better(self.metric, self.score(seed_id), self.score(self.holds.get(track))):
                self.holds[track] = seed_id
                self.idle[track] = 0
        if call["role"] == "receiver":
            body = response["body"] if effect["status"] in APPLIED else None
            self.receive(call, call["milestone"], effect["status"], body["decisions"] if body else [])
            for time, slot in effect.get("repeated", ()):
                del self.offers[call["actor"], time][slot]
                self.dropped += 1
        if effect.get("evaluation"):
            call["artifact"] = effect["artifact"]
        if effect.get("step_result"):
            self.record_step(call, effect["step_result"])
        if effect.get("stop"):
            self.attempt(call, effect["stop"], reason=effect.get("reason"))
        for home, stop in effect.get("closed") or ():
            self.attempt(self.calls[home], stop)

    def settle(self, args, effect):
        eid, score = effect["evaluation"], effect["score"]
        call = self.calls[eid.removeprefix("proposal-")] if eid.startswith("proposal-") else None
        self.evaluated(effect, call)
        self.eval_hits[eid] = effect["hit"]
        if eid.startswith("final-"):
            self.finals.append(score)
        elif call:
            if effect.get("step_result"):
                self.record_step(call, effect["step_result"], evaluation=eid)
            if effect.get("stop"):
                self.attempt(call, effect["stop"])
            for home, stop in effect.get("closed") or ():
                self.attempt(self.calls[home], stop)
        else:
            self.candidates["initial"] = dict(score=score, artifact=self.initial, author="initial")
            self.seen[self.initial] = "initial"
            self.best = score
            self.holds = dict.fromkeys(self.paths, "initial")
            self.cross(effect["triggered"], None)

    def evaluated(self, effect, call):
        eid, score = effect["evaluation"], effect["score"]
        rows = self.store.get(effect["feedback"])
        times = self.scoring.get(eid, {})
        track, number = (call["actor"], call["round"]) if call else (None, None)
        detail = feedback_detail(rows) if effect["status"] != "ok" else None
        if detail is not None:
            self.eval_details[eid] = detail
        self.evaluations.append(
            dict(
                evaluation=eid,
                track=track,
                round=number,
                step=call and call["step"],
                call=call and call["call"],
                tokens=self.tokens,
                split="heldout" if eid.startswith("final-") and self.task["heldout"] else "training",
                status=effect["status"],
                score=score,
                detail=detail,
                cache_hit=effect["hit"],
                instances_charged=effect["charge"],
                instances=[dict(status=row["status"], score=row["score"]) for row in rows],
                started=times.get("scoring"),
                ended=times.get("scored"),
                seconds=difference(times.get("scored"), times.get("scoring")),
            )
        )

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
            self.triggers[event["time"]] = event["trigger"]
            for track, batch in event["batches"].items():
                self.offers[track, event["time"]] = batch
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
                step=call["step"],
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
        commands, tools, failed, last_failed = command_diagnostics(events)
        turns = reply["turns"] if reply else []
        kinds = Counter(row["kind"] for row in rows)
        self.behaviour.append(
            dict(
                track=call["actor"],
                round=call["round"],
                kind=call["kind"],
                step=call["step"],
                call=call["call"],
                score=None,
                kept=None,
                decision=None,
                tokens=self.tokens if reply else None,
                began=call["began"],
                seconds=reply and reply["duration"],
                input_tokens=reported(turns, "input"),
                thinking_tokens=reported(turns, "reasoning_subset"),
                completed=None if reply is None else not fault,
                fault=fault or None,
                error=clip(reply.get("error")) if reply else None,
                interrupted=None if reply is None else fault == "interrupted",
                command_count=None if commands is None else len(commands),
                failed_commands=failed,
                last_failed_command=last_failed,
                file_edits=None if tools is None else tools.get("file_change", 0),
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
        self.last_behaviour[call["call"]] = len(self.behaviour) - 1

    def behave_receiver(self, call, reply, effect):
        events = reply["events"] if reply and reply["workspace"] else None
        fault = reply["fault"] if reply else None
        commands, tools, failed, last_failed = command_diagnostics(events)
        turns = reply["turns"] if reply else []
        self.receiver_behaviour.append(
            dict(
                track=call["actor"],
                round=call["round"],
                call=call["call"],
                milestone=call["milestone"],
                tokens=self.tokens if reply else None,
                began=call["began"],
                seconds=reply and reply["duration"],
                input_tokens=reported(turns, "input"),
                thinking_tokens=reported(turns, "reasoning_subset"),
                completed=None if reply is None else not fault,
                fault=fault or None,
                error=clip(reply.get("error")) if reply else None,
                status=effect.get("status") if effect else None,
                command_count=None if commands is None else len(commands),
                failed_commands=failed,
                last_failed_command=last_failed,
                tool_events=tools,
                inspected_code=inspected_artifact(
                    [e for e in events if isinstance(e, dict)] if events is not None else None,
                    self.task.get("artifact"),
                ),
            )
            | {"try": call["number"]}
        )

    def receive(self, call, time, status, rows):
        """One batch of offers, decided by the track's orchestrator."""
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
                    trigger=self.triggers.get(time),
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
                )
                | {"try": call["number"]}
            )

    def attempt(self, call, stop, reason=None):
        row, track = stop["attempt"], call["actor"]
        home = stop["home"]
        artifact = stop["artifact"]
        eid = stop["evaluation"]
        hit = self.eval_hits.get(eid) if eid else None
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
        improved_parent = None if change is None else better(self.metric, change, 0)
        detail = clip(reason) if reason else (self.eval_details.get(eid) if row["status"] != "ok" else None)
        outcome = classify_outcome(row["status"], row["global"], row["local"], improved_parent, same, seen)
        self.rounds[track] = call["round"]
        self.idle[track] = 0 if row["local"] else self.idle[track] + 1
        if row["local"]:
            self.holds[track] = row["id"]
        self.best = row["best"]
        round_calls = self.round_calls.get(home, [call["call"]])
        tries = [(cid, n) for cid in round_calls for n in range(1, self.calls[cid]["number"] + 1)]
        traced = [key for key in tries if key in self.traced]
        step_fields = ("step", "call", "score", "status", "kept", "decision", "error", "evaluation")
        steps = [{k: step[k] for k in step_fields} for step in self.round_steps.get(home, ())]
        self.attempts.append(
            dict(
                id=row["id"],
                track=track,
                round=call["round"],
                kind=row["kind"],
                call=home,
                tokens=row["tokens"],
                parent=parent,
                parent_score=self.score(parent),
                reference=reference,
                reference_score=self.score(reference),
                status=row["status"],
                outcome=outcome,
                failure_detail=detail,
                score=row["score"],
                score_change=change,
                gain=row.get("gain"),
                cost=row.get("cost"),
                progress=row.get("progress"),
                improved_parent=improved_parent,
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
                step_count=len(steps),
                steps=steps,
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
    names = "track", "round", "kind", "call", "try", "tokens", "status", "score"
    names += "track_best", "track_best_score"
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
        redirections=log.redirections,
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
        ref_only = retained = kept = None
        if combined and following and following["reference"]:
            ref_only, retained, kept = log.retention(
                following["parent"], following["reference"], following["id"]
            )
        records.append(
            row
            | dict(
                next=following and following["id"],
                next_call=following and following["call"],
                next_status=following and following["status"],
                next_score=score,
                next_improved_track=following and following["improved_track"],
                next_improved_run=following and following["improved_run"],
                combine_change_from_own=difference(score, row["own_score"]) if combined else None,
                combine_change_from_offer=difference(score, row["offer_score"]) if combined else None,
                combine_reference_only_lines=ref_only,
                combine_retained_lines=retained,
                combine_retained_material=kept,
            )
        )
    return dict(records=records, receivers=log.receiver_behaviour, unserved=log.unserved, dropped=log.dropped)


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
    names = "id", "track", "round", "kind", "call", "try", "tokens", "score"
    return dict(
        segment=log.segment,
        total=total(current),
        roles={role: total([row for row in current if row["role"] == role]) for role in roles},
        tracks={
            track: total([row for row in current if row["track"] == track])
            | dict(
                roles={
                    role: total([r for r in current if r["track"] == track and r["role"] == role])
                    for role in ("worker", "receiver", "redirect")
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


def average(values):
    known = [v for v in values if v is not None]
    return sum(known) / len(known) if known else None


def summarize(run):
    """Compact diagnostic overview of a run, built directly from its log and trace."""
    log = Log(run)
    cfg = log.header["config"]
    spent = budget(log)
    ex = exchanges(log)
    dirs = directions(log)
    sel = parent_selection(log)

    initial = log.score("initial")
    best = log.best
    speedup = (
        round(initial / best, 3)
        if log.metric == "min" and initial is not None and best is not None and initial > 0 and best > 0
        else None
    )
    total_tokens = spent["total"]["tokens"]
    roles = {
        role: dict(
            calls=row["calls"],
            tokens=row["tokens"],
            share=round(row["tokens"] / total_tokens, 4) if total_tokens else 0.0,
        )
        for role, row in spent["roles"].items()
    }

    max_parent_uses = {}
    for row in sel["parents"]:
        track = row["track"]
        max_parent_uses[track] = max(max_parent_uses.get(track, 0), row["assignments"])

    tracks = []
    for track in log.paths:
        attempts = [row for row in log.attempts if row["track"] == track]
        behaviours = [row for row in log.behaviour if row["track"] == track]
        t_tokens = spent["tracks"][track]["tokens"]
        tracks.append(
            dict(
                track=track,
                attempts=len(attempts),
                improvements=sum(bool(row["improved_track"]) for row in attempts),
                optimize_rounds=sum(row["kind"] == "optimize" for row in attempts),
                idle_rounds=log.idle[track],
                best_score=log.score(log.holds.get(track)),
                tokens=t_tokens,
                avg_tokens_per_round=round(t_tokens / len(attempts), 1) if attempts else None,
                avg_candidate_versions=average([row["candidate_versions"] for row in attempts]),
                avg_commands=average([row["command_count"] for row in behaviours]),
                avg_seconds=average([row["seconds"] for row in behaviours]),
                max_attempts_on_parent=max_parent_uses.get(track, 0),
            )
        )

    outcomes = dict(Counter(row["outcome"] for row in log.attempts))
    kinds = {}
    for row in log.attempts:
        of = kinds.setdefault(
            row["kind"], dict(rounds=0, steps=0, kept_steps=0, improved_track=0, improved_run=0, tokens=0)
        )
        of["rounds"] += 1
        of["steps"] += row["step_count"]
        of["kept_steps"] += sum(bool(step["kept"]) for step in row["steps"])
        of["improved_track"] += bool(row["improved_track"])
        of["improved_run"] += bool(row["improved_run"])
        of["tokens"] += row["cost"]
    progress = dict(Counter(row["progress"] for row in log.attempts if row["progress"]))
    recent_failures, seen_details = [], set()
    for row in reversed(log.attempts):
        if row["status"] == "ok" and row["failure_detail"] is None:
            continue
        key = row["status"], row["failure_detail"]
        if key in seen_details:
            continue
        seen_details.add(key)
        recent_failures.append(
            dict(
                id=row["id"],
                track=row["track"],
                round=row["round"],
                status=row["status"],
                detail=row["failure_detail"],
            )
        )
        if len(recent_failures) >= 5:
            break
    recent_failures.reverse()

    failed_cmds = [
        dict(track=row["track"], round=row["round"], call=row["call"]) | row["last_failed_command"]
        for row in log.behaviour
        if row["last_failed_command"] is not None
    ][-3:]

    by_milestone = {}
    for row in dirs["similarity"]:
        by_milestone.setdefault((row["milestone"], row["tokens"]), []).append(row)
    diversity = [
        dict(
            milestone=milestone,
            tokens=tokens,
            pairs=len(rows),
            identical_pairs=sum(bool(r["identical"]) for r in rows),
            mean_lines_in_common=round(sum(r["lines_in_common"] for r in rows) / len(rows), 4),
            max_lines_in_common=round(max(r["lines_in_common"] for r in rows), 4),
        )
        for (milestone, tokens), rows in by_milestone.items()
    ]

    ex_rows = ex["records"]
    actions = dict(Counter(row["action"] or "none" for row in ex_rows))
    combines = [row for row in ex_rows if row["action"] == "combine" and row["status"] == "combine"]
    receivers = ex["receivers"]
    known_inspected = [row["inspected_code"] for row in receivers if row["inspected_code"] is not None]
    exchange_summary = dict(
        slots=len(ex_rows),
        unserved=len(ex["unserved"]),
        repeated_offers=sum(bool(row["offered_before"]) for row in ex_rows),
        dropped_offers=ex["dropped"],
        triggers=dict(Counter(row["trigger"] for row in ex_rows if row["trigger"])),
        actions=actions,
        combines=dict(
            total=len(combines),
            improved_track=sum(bool(row["next_improved_track"]) for row in combines),
            improved_run=sum(bool(row["next_improved_run"]) for row in combines),
            retained_material=sum(bool(row["combine_retained_material"]) for row in combines),
            avg_retained_lines=average([row["combine_retained_lines"] for row in combines]),
        ),
        receivers=dict(
            calls=len(receivers),
            tokens=spent["roles"].get("receiver", {}).get("tokens", 0),
            inspected_code=sum(bool(x) for x in known_inspected) if known_inspected else None,
            inspected_rate=round(sum(bool(x) for x in known_inspected) / len(known_inspected), 4)
            if known_inspected
            else None,
        ),
    )

    improvements = []
    previous = initial
    for row in spent["improvements"]:
        improvements.append(row | dict(delta=difference(row["score"], previous)))
        previous = row["score"]

    return dict(
        overview=dict(
            run=log.header["run_id"],
            model=cfg.get("model"),
            harness=cfg.get("harness"),
            provider=log.header.get("provider"),
            stop=log.stop,
            metric=log.metric,
            initial_score=initial,
            best_score=best,
            score_change=difference(best, initial),
            speedup=speedup,
            tokens=total_tokens,
            tokens_since_last_improvement=spent["tokens_since_last_improvement"],
            cost=spent["total"]["cost"],
            attempts=len(log.attempts),
            steps=len(log.steps),
            improvements=len(improvements),
        ),
        roles=roles,
        tracks=tracks,
        kinds=kinds,
        outcomes=outcomes,
        progress=progress,
        steps=[
            {
                k: step[k]
                for k in (
                    "track",
                    "round",
                    "kind",
                    "step",
                    "call",
                    "score",
                    "status",
                    "kept",
                    "decision",
                    "error",
                )
            }
            for step in log.steps
        ],
        recent_failures=recent_failures,
        recent_failed_commands=failed_cmds,
        diversity=diversity,
        exchanges=exchange_summary,
        redirections=log.redirections,
        improvements=improvements,
    )


def format_summary(data):
    """Human-readable diagnostic view of `summarize(run)`."""
    ov = data["overview"]
    speedup = f" ({ov['speedup']}x)" if ov["speedup"] is not None else ""
    stale = ov["tokens_since_last_improvement"]
    stale_text = "n/a" if stale is None else f"{stale:,}"
    lines = [
        f"Run {ov['run']} | {ov['harness']}:{ov['model']} | stop={ov['stop']}",
        f"Score ({ov['metric']}): {ov['initial_score']} -> {ov['best_score']}{speedup} | "
        f"attempts={ov['attempts']} improvements={ov['improvements']}",
        f"Tokens: {ov['tokens']:,} | since_last_improvement={stale_text}"
        + (f" | cost={ov['cost']:.4f}" if ov["cost"] is not None else ""),
    ]
    if data["roles"]:
        parts = [
            f"{role}={row['tokens']:,} ({row['calls']} calls, {row['share'] * 100:.1f}%)"
            for role, row in data["roles"].items()
        ]
        lines.append("Roles: " + ", ".join(parts))
    if data["kinds"]:
        parts = [
            f"{kind}={row['rounds']} ({row['steps']} steps, {row['kept_steps']} kept, "
            f"{row['improved_track']} track gains, {row['tokens']:,} tokens)"
            for kind, row in sorted(data["kinds"].items())
        ]
        lines.append("Rounds: " + ", ".join(parts))
    if data["outcomes"]:
        parts = [f"{k}={v}" for k, v in sorted(data["outcomes"].items())]
        lines.append("Outcomes: " + ", ".join(parts))
    if data["progress"]:
        lines.append("Progress: " + ", ".join(f"{k}={v}" for k, v in sorted(data["progress"].items())))
    if data["tracks"]:
        lines.append("Tracks:")
        for row in data["tracks"]:
            tok = "n/a" if row["avg_tokens_per_round"] is None else f"{row['avg_tokens_per_round']:,.0f}"
            ver = "n/a" if row["avg_candidate_versions"] is None else f"{row['avg_candidate_versions']:.1f}"
            cmd = "n/a" if row["avg_commands"] is None else f"{row['avg_commands']:.1f}"
            sec = "n/a" if row["avg_seconds"] is None else f"{row['avg_seconds']:.1f}s"
            lines.append(
                f"  {row['track']}: best={row['best_score']} rounds={row['attempts']} "
                f"optimize={row['optimize_rounds']} "
                f"gains={row['improvements']} idle={row['idle_rounds']} "
                f"tok/rnd={tok} edits/rnd={ver} cmds/rnd={cmd} sec/rnd={sec}"
            )
    if data.get("steps"):
        lines.append("Steps:")
        grouped = {}
        for row in data["steps"]:
            grouped.setdefault((row["track"], row["round"], row["kind"]), []).append(row)
        for (track, round_no, kind), rows in grouped.items():
            parts = []
            for row in rows:
                val = f"score={row['score']}" if row["score"] is not None else f"status={row['status']}"
                parts.append(f"#{row['step']} {val} {row['decision']}")
            lines.append(f"  {track}:r{round_no} ({kind}): " + ", ".join(parts))
    if data["improvements"]:
        lines.append("Global improvements:")
        for row in data["improvements"]:
            lines.append(f"  {row['id']} (tokens={row['tokens']:,}): {row['score']} (delta={row['delta']})")
    if data["diversity"]:
        lines.append("Diversity by milestone:")
        for row in data["diversity"]:
            lines.append(
                f"  m={row['milestone']} (tokens={row['tokens']:,}): "
                f"mean_common={row['mean_lines_in_common']:.2f} "
                f"max_common={row['max_lines_in_common']:.2f} "
                f"identical={row['identical_pairs']}/{row['pairs']}"
            )
    ex = data["exchanges"]
    if ex["slots"] or ex["receivers"]["calls"]:
        cb = ex["combines"]
        rv = ex["receivers"]
        inspected = "n/a" if rv["inspected_rate"] is None else f"{rv['inspected_rate'] * 100:.0f}%"
        lines.append(
            f"Exchanges: slots={ex['slots']} unserved={ex['unserved']} repeated={ex['repeated_offers']} "
            f"dropped={ex['dropped_offers']} "
            f"{'triggers=' + str(ex['triggers']) + ' ' if ex['triggers'] else ''}"
            f"actions={ex['actions']} | combines={cb['total']} "
            f"(track_gains={cb['improved_track']}, retained>=3={cb['retained_material']}) | "
            f"receivers={rv['calls']} (inspected_code={inspected})"
        )
    if data["redirections"]:
        lines.append(f"Redirections ({len(data['redirections'])}):")
        for row in data["redirections"]:
            seed = f"seed={row['seed']}" + (f" ({row['seed_id']})" if row.get("seed_id") else "")
            lines.append(
                f"  {row['track']}:r{row['round']} (tokens={row['tokens']:,}) {seed}: {row['diagnosis']}"
            )
    if data["recent_failures"]:
        lines.append("Recent failures:")
        for row in data["recent_failures"]:
            lines.append(f"  {row['id']} [{row['status']}]: {row['detail']}")
    if data["recent_failed_commands"]:
        lines.append("Recent failed commands:")
        for row in data["recent_failed_commands"]:
            tail_text = f" -> {row['output_tail']}" if row["output_tail"] else ""
            lines.append(
                f"  {row['track']}:r{row['round']} exit={row['exit_code']} `{row['command']}`{tail_text}"
            )
    return "\n".join(lines)
