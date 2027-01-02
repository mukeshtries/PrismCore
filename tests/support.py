"""Helpers shared by the tests: scripted replies, workspace edits and small trusted drivers."""

import hashlib
import subprocess
import sys
from pathlib import Path

from prismcore.config import SCRIPTED, Config
from prismcore.evaluation import sandbox
from prismcore.evaluation.external import External
from prismcore.evaluation.task import Task
from prismcore.providers.base import Reply
from prismcore.providers.codex import Codex
from prismtrace.serialization import parse

PYTHON = str(Path(sys.executable).resolve())
PREFIX = str(Path(sys.base_prefix).resolve())


def offline(**settings):
    """The demo profile: three rounds, a 10,000-token budget and dispatch-order commits."""
    return Config.profile("offline", **settings)


def live(**settings):
    """A live solo configuration for a stub binary. Nothing here can reach a model."""
    settings = dict(model="test-model", tokens=100_000, rounds=1) | settings
    return Config.profile("solo", live=True, **(SCRIPTED | settings))


# Every stub answers the login check, and proves that only the fake login was linked into a clean home.
LOGIN = """#!{python}
import json, os, pathlib, sys
home = pathlib.Path(os.environ['CODEX_HOME'])
linked = os.listdir(home)
if sys.argv[-2:] == ['login', 'status']:
    assert linked == ['auth.json'] and (home / 'auth.json').read_text() == 'fake login'
    print('Logged in using ChatGPT')
    sys.exit()
def show(**event):
    print(json.dumps(event), flush=True)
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
