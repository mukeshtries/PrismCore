"""Helpers shared by the tests: scripted replies, workspace edits and small trusted drivers."""

import hashlib
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from prismcore.config import SCRIPTED, Config
from prismcore.evaluation import sandbox
from prismcore.evaluation.external import External
from prismcore.evaluation.task import Task, demo
from prismcore.orchestration.policy import Policy
from prismcore.providers.base import Reply
from prismcore.providers.codex import Codex
from prismcore.runtime.engine import Run, audit, pause
from prismtrace.serialization import parse
from prismtrace.storage import Store

PYTHON = str(Path(sys.executable).resolve())
PREFIX = str(Path(sys.base_prefix).resolve())


def offline(profile=None, **settings):
    """A scripted run: nine tracks, a 10,000-token budget and dispatch-order commits."""
    return Config.build(profile, **settings)


def live(**settings):
    """A live configuration of one track for a stub binary. Nothing here can reach a model."""
    settings = SCRIPTED | dict(ordered=False, model="test-model", tokens=100_000) | settings
    return Config.build("solo", live=True, **settings)


@contextmanager
def rounds(number):
    """Give every track this many rounds. A run then has nothing left to do before its budget is spent, so it
    pauses. PrismCore itself has no such limit."""
    order = Policy.order

    def few(policy, ready, tracks):
        return order(policy, [track for track in ready if track.round < number], tracks)

    with patch.object(Policy, "order", few):
        yield


# Every stub answers the login check, and proves that only the fake login was linked into a clean home. It also
# writes the analysis that comes before the search, so the rest of a stub is about the calls after that.
LOGIN = """#!{python}
import json, os, pathlib, sys
home = pathlib.Path(os.environ['CODEX_HOME'])
linked = sorted(os.listdir(home))
if sys.argv[-2:] == ['login', 'status']:
    # A worker's sessions are linked too, because they are kept with the run.
    assert linked in (['auth.json'], ['auth.json', 'sessions']) and (home / 'auth.json').read_text() == 'fake login'
    print('Logged in using ChatGPT')
    sys.exit()
def show(**event):
    print(json.dumps(event), flush=True)
if '--output-schema' in sys.argv:
    wanted = json.loads(pathlib.Path(sys.argv[sys.argv.index('--output-schema') + 1]).read_text())['required']
    if 'bottlenecks' in wanted:
        sys.stdin.read()
        show(type='thread.started', thread_id='analysis')
        show(type='turn.started')
        show(type='item.completed', item=dict(id='a', type='agent_message', text=json.dumps(dict.fromkeys(wanted, 'x'))))
        show(type='turn.completed', usage=dict(input_tokens=50, output_tokens=50))
        sys.exit()
"""


def stub(root, code, **settings):
    """The Codex adapter with a stub binary, a fake saved login and a fake home, as after a preflight."""
    home = root / "codex-home"
    home.mkdir(exist_ok=True)
    provider = Codex("test-model", "high", **settings)
    provider.home, provider.auth, provider.binary = home, home / "auth.json", root / "stub.py"
    provider.auth.write_text("fake login")
    provider.binary.write_text(LOGIN.format(python=PYTHON) + code)
    provider.binary.chmod(0o700)
    provider.catalogs = {False: "{}", True: "{}"}
    provider.ready = True
    return provider


def reply(body=None, tokens=100, **fields):
    # Every call reads a prompt, so a one-token reply is one input token.
    return Reply(body, [dict(input=tokens - tokens // 2, output=tokens // 2)], **fields)


def edit(request, work, code, change="update", tokens=100):
    """What a worker does: leave the candidate in the artifact file and report in a short message."""
    (work / request.artifact).write_text(code)
    return reply(dict(summary="trial", change=change), tokens)


def own_code(actor):
    """A demo candidate that only this track of a nine-track run writes. Each one beats the initial one."""
    group, track = (*map(int, actor.split(".")), 1)[:2]
    return f"[{group},{track},2]"


def records(work):
    """The offers of a receiver workspace, keyed by slot."""
    return {
        folder.name: parse((folder / "record.json").read_text()) for folder in (work / "offers").iterdir()
    }


def decisions(actions, note="use the other approach"):
    return {
        "decisions": [
            dict(slot=key, action=value, reason="fit", note=note if value == "combine" else None)
            for key, value in actions.items()
        ]
    }


def ignore_all(work, tokens=100):
    return reply(decisions(dict.fromkeys(records(work), "ignore")), tokens)


def attempts(text):
    return [parse(line) for line in text.splitlines()]


def workspaces(store, role="worker"):
    """Every recorded call of a role: its start effect with the prompt and files read back."""
    rows = []
    for op, row in store.read():
        if op == "start" and row["effect"]["role"] == role:
            effect = row["effect"]
            files = {path: store.get(key) for path, key in effect["files"].items()}
            rows.append(
                dict(effect, call=row["args"]["call"], prompt=store.get(effect["prompt"]), files=files)
            )
    return rows


def nested_sandbox():
    """Whether this process may start a sandbox. It cannot from inside another one."""
    if not sandbox.supported():
        return False
    probe = ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"]
    return subprocess.run(probe, capture_output=True).returncode == 0


def external(
    root, code, training, *, limits=None, artifact="candidate.txt", initial="", metric="max", **fields
):
    """A task whose evaluator is the given driver source, written under root."""
    root.mkdir(parents=True, exist_ok=True)
    file = root / "driver.py"
    file.write_text(code)
    spec = dict(entry=[PYTHON, "driver.py"], files={"driver.py": hashlib.sha256(code.encode()).hexdigest()})
    if limits:
        spec.update(limits=limits, toolchain=[PREFIX])
    task = Task("public", initial, metric, training, artifact=artifact, evaluator=spec, **fields)
    return task, External(task, {"driver.py": file})


# A FrontierCS-style rule: run the candidate once per instance, score a failed instance 0, take the mean.
PER_INSTANCE = r"""
import json, subprocess, sys
from pathlib import Path

request = json.load(sys.stdin)
rows = []
for n, instance in enumerate(request["instances"]):
    child = Path(request["work"]) / f"child-{n}"
    child.mkdir()
    (child / request["name"]).write_text(request["artifact"])
    (child / "instance.json").write_text(json.dumps(instance["input"]))
    report = Path(request["work"]) / f"report-{n}.json"
    command = [sys.executable, request["name"]]
    launcher = [*request["sandbox"], "--root", str(child), "--report", str(report), "--", *command]
    subprocess.run(launcher, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    outcome = json.loads(report.read_text())
    status = outcome["status"]
    if status == "ok":
        try:
            answer = json.loads((child / "answer.json").read_text())
            status = "ok" if answer == instance["expected"] else "wrong_answer"
        except (OSError, ValueError):
            status = "invalid_output"
    rows.append(dict(status=status, score=1 if status == "ok" else 0, feedback=outcome["memory_limit"]))
print(json.dumps(dict(status="ok", score=sum(row["score"] for row in rows) / len(rows), feedback=rows)))
"""


ANALYSIS = dict(bottlenecks="b", opportunities="o", brief="b")


def check_sessions(case, serve, provider, model, seen, shell, finish):
    """A multi-step optimize round through a real CLI, paused in its middle and resumed.

    The adapter's test says how its stand-in works: `seen(request)` is everything the model is shown, and
    `shell(command)` and `finish(**body)` are its two answers. `provider(server)` is the adapter.
    """
    path, told = case.root / "run", []

    def respond(request):
        text = seen(request)
        if "write a brief that helps" in text:
            return finish(**ANALYSIS)
        told.append(text)
        if len(told) == 7:
            threading.Thread(target=pause, args=(path,)).start()
        return [
            shell("echo '[5,5,4]' > candidate.json; echo ROUND-$((0+1))"),
            finish(summary="moved", change="round one"),
            shell("echo ROUND-$((1+1))"),
            finish(summary="nothing", change="round two"),
            shell("echo '[5,5,3]' > candidate.json; echo STEP-$((0+1))"),
            finish(summary="step one", change="moved to [5,5,3]"),
            shell("sleep 60"),
            shell("echo '[0,0,0]' > candidate.json"),
            finish(summary="step two", change="worse edit undone"),
        ][len(told) - 1]

    with serve(respond) as server, rounds(3):
        cfg = offline(
            "solo", model=model, stall_rounds=1, speculative_grace=0, optimize_steps=2, explore_fixes=0
        )
        half = Run(path, cfg, demo(), provider(server)).execute()
        case.assertEqual((half["stop"], len(half["trace"]), len(told)), ("paused", 2, 7))
        case.assertEqual([row["fault"] for row in half["held"]], ["interrupted"])
        report = Run.resume(path, provider=provider(server)).execute()
    case.assertEqual(getattr(server, "unexpected", []), [])
    case.assertEqual([row["kind"] for row in report["trace"]], ["explore", "explore", "optimize"])
    case.assertEqual((report["winner"]["artifact"], report["winner"]["score"]), ("[5,5,3]\n", 2.0))
    # The second explorer is new. The optimizer remembers the first one (which made the best version),
    # and step 2 of optimize remembers both round 1 and step 1 across the pause.
    marks = ("ROUND-1", "ROUND-2", "STEP-1")
    case.assertEqual(
        [[mark for mark in marks if mark in text] for text in told],
        [
            [],
            ["ROUND-1"],
            [],
            ["ROUND-2"],
            ["ROUND-1"],
            ["ROUND-1", "STEP-1"],
            ["ROUND-1", "STEP-1"],
            ["ROUND-1", "STEP-1"],
            ["ROUND-1", "STEP-1"],
        ],
    )
    # Step 1 of optimize starts with round 1's result; step 2 starts with step 1's result.
    case.assertIn("Last step result: score 3.0; kept.", told[4])
    case.assertIn("Last step result: score 2.0; kept.", told[6])
    # A continued session is charged only for what it adds.
    store = Store(path)
    replies = [store.get(row["args"]["response"]) for op, row in store.read() if op == "reply"]
    spent = [sum(turn.get("input", 0) for turn in reply["turns"]) for reply in replies if reply["session"]]
    case.assertEqual((len(spent), spent[:3], spent[4]), (5, [200, 200, 200], 200))
    case.assertEqual(report, audit(path))
