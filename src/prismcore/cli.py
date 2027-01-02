"""Command-line interface for offline and explicitly opted-in live runs."""

import argparse
import signal
import sys
from contextlib import contextmanager
from pathlib import Path

from prismtrace.serialization import encode, parse
from prismtrace.storage import Store

from .config import EXCHANGES, HARNESSES, ORCHESTRATIONS, PROFILES, SCHEDULES, Config
from .evaluation.external import External
from .evaluation.task import demo, load
from .orchestration.planning import preview
from .providers.claude import Claude
from .providers.codex import Codex
from .providers.cursor import Cursor
from .providers.scripted import Scripted
from .runtime.engine import Run, audit, fork, pause, replay


def parser():
    cli = argparse.ArgumentParser(prog="prismcore", description="Local evaluator-driven search")
    actions = cli.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("preview", "Estimate calls and usage without running"),
        ("run", "Start a new run in a private directory"),
        ("pause", "Request a pause after admitted work settles"),
        ("resume", "Resume a paused or interrupted run"),
        ("fork", "Copy a clean prefix into an independent budget"),
        ("audit", "Verify a run without calling a provider or evaluator"),
        ("report", "Read the saved report"),
    ):
        cmd = actions.add_parser(name, help=help_text, argument_default=argparse.SUPPRESS)
        if name != "preview":
            cmd.add_argument("path", type=Path)
        if name == "fork":
            cmd.add_argument("destination", type=Path)
        if name == "preview":
            cmd.add_argument("--measured", type=Path, help="use a prior run's role averages")
        if name in ("run", "resume"):
            cmd.add_argument("--task", type=Path, help="JSON task, with its evaluator if it has one")
        if name in ("run", "preview"):
            cmd.add_argument("--profile", choices=list(PROFILES))
            cmd.add_argument("--method", choices=ORCHESTRATIONS)
            for key in ("k", "depth", "seed"):
                cmd.add_argument("--" + key, type=int)
            cmd.add_argument(
                "--no-directions", action="store_false", dest="directions", help="leave out the directions"
            )
            cmd.add_argument("--recon", action="store_true", dest="recon", help="run pre-search analysis")
            cmd.add_argument(
                "--no-recon", action="store_false", dest="recon", help="skip pre-search analysis"
            )
            cmd.add_argument("--harness", choices=HARNESSES, help="the agent CLI of a live run")
            cmd.add_argument("--config", type=Path, help="JSON configuration defaults")
        if name in ("run", "preview", "resume"):
            cmd.add_argument("--live", action="store_true", help="opt in to live calls of the agent CLI")
            cmd.add_argument("--model")
            cmd.add_argument("--effort", choices=["low", "medium", "high", "xhigh"])
        if name == "resume":
            cmd.add_argument("--approve", help="record explicit approval for identity changes")
        if name in ("run", "preview", "fork", "resume"):
            cmd.add_argument("--schedule", choices=SCHEDULES)
            cmd.add_argument(
                "--exchange", choices=EXCHANGES, help="who decides on offers: orchestrators or a rule"
            )
            cmd.add_argument("--levels", type=parse, help="JSON mapping from level to milestones")
            for key in ("parallel", "evaluation_parallel", "call_failures", "round_steps"):
                cmd.add_argument("--" + key.replace("_", "-"), type=int)
            for key in ("call_timeout", "patience", "grace", "backoff", "outage"):
                cmd.add_argument("--" + key.replace("_", "-"), type=float, help="seconds")
            cmd.add_argument(
                "--drafts",
                action=argparse.BooleanOptionalAction,
                help="score the versions a worker saves during its round, and keep the best",
            )
        if name in ("run", "preview", "fork"):
            for key in (
                "rounds",
                "tokens",
                "wall",
                "evaluations",
                "reserve",
                "max_response",
                "min_samples",
                "speculative_grace",
                "combine_grace",
                "stall_rounds",
                "max_redirects",
            ):
                cmd.add_argument("--" + key.replace("_", "-"), type=int)
            for key in ("explore_weight", "reward_decay", "speculative_edit_ratio", "worth"):
                cmd.add_argument("--" + key.replace("_", "-"), type=float)
            cmd.add_argument(
                "--prices", type=parse, help="JSON per-token input, cached_input and output prices"
            )
            cmd.add_argument("--cost", type=float)
            cmd.add_argument("--hard", action="store_true", help="interrupt active providers on a limit")
            cmd.add_argument(
                "--dispatch-order", action="store_true", dest="ordered", help="scripted runs only"
            )
            cmd.add_argument("--completion-order", action="store_false", dest="ordered")
    return cli


def task_spec(path):
    if path is None:
        return demo(), None
    task, sources = load(path)
    return task, External(task, sources) if sources else None


def configuration(options):
    path = options.pop("config", None)
    defaults = parse(path.read_text()) if path else {}
    if not isinstance(defaults, dict) or "live" in defaults:
        raise ValueError("use the explicit --live switch")
    settings = defaults | options
    name = settings.pop("profile", "offline")
    if settings.get("live") and ("tokens" not in settings or not settings.get("model")):
        raise ValueError("live use requires explicit profile, model and token budget")
    if settings.get("live") and any(settings.get(name) is None for name in ("backoff", "outage")):
        raise ValueError("live use requires backoff and outage")
    return Config.profile(name, **settings)


def backend(config, task):
    if not config.live:
        return Scripted(config.seed)
    # The toolchain an agent may read, and the command that proves it runs, come from the task.
    harness = {"codex": Codex, "claude": Claude, "cursor": Cursor}[config.harness]
    return harness(
        config.model, config.effort, toolchain=task.toolchain, check=(task.evaluator or {}).get("check")
    )


@contextmanager
def pausing(path):
    """An interrupt asks the run to pause, so its agents stop and its work is kept."""

    def request(number, frame):
        (path / "pause").touch(mode=0o600)

    before = {number: signal.signal(number, request) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def execute(args):
    options = vars(args)
    command = options.pop("command")
    path = options.pop("path", None)
    if command == "audit":
        return audit(path)
    if command == "report":
        return parse((path / "report.json").read_text())
    if command == "pause":
        pause(path)
        return {"pause_requested": True}
    if command == "fork":
        return fork(path, options.pop("destination"), **options)
    task_path = options.pop("task", None)
    if command == "run" and options.get("live") and task_path is None:
        raise ValueError("live use requires an explicit task")
    if command == "resume":
        store = Store(path)
        approval = options.pop("approve", None)
        with store.lock(shared=True):
            state = replay(store, incomplete=True, approve=approval)
        if state.cfg.live != options.pop("live", False):
            raise ValueError("resume requires the original mode and explicit live opt-in")
        config = Config(**(state.cfg.record() | options))
        task, scorer = task_spec(task_path) if task_path else (state.task, None)
        if config.live:
            print(encode(preview(config)), file=sys.stderr, flush=True)
        run = Run.resume(
            path, config=config, task=task, scorer=scorer, provider=backend(config, task), approve=approval
        )
        with pausing(path):
            return run.execute()
    measured = options.pop("measured", None)
    config = configuration(options)
    if command == "preview":
        report = audit(measured) if measured else None
        roles = (
            report["roles"]
            if report and report["live"] == config.live and report["model"] == config.model
            else None
        )
        return preview(config, roles)
    if config.live and task_path is None:
        raise ValueError("live use requires an explicit task")
    task, scorer = task_spec(task_path)
    provider = backend(config, task)
    if config.live:
        print(encode(preview(config)), file=sys.stderr, flush=True)
        provider.preflight()
    run = Run(path, config, task, provider, scorer=scorer)
    with pausing(path):
        return run.execute()


def main(argv=None):
    cli = parser()
    try:
        print(encode(execute(cli.parse_args(argv))))
    except (ValueError, OSError, TypeError, KeyError, AttributeError, OverflowError) as error:
        cli.error(str(error))
