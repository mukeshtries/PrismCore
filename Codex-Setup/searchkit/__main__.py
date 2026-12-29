"""Single entry point for the offline and explicitly opted-in live profiles."""

import argparse
import os
import sys
from dataclasses import asdict
from pathlib import Path

from .codex import Codex
from .config import Config
from .external import External
from .provider import Scripted
from .runtime import Run, audit, fork, pause, preview, replay
from .storage import Store
from .task import Task, demo
from .worker import encode, parse


def parser():
    cli = argparse.ArgumentParser(prog="python3 -m searchkit", description="Local evaluator-driven search")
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
            cmd.add_argument("--task", type=Path, help="JSON task with optional trusted Python checker")
        if name in ("run", "preview"):
            cmd.add_argument("--profile", choices=["offline", "reference", "lean", "solo"])
            for key in ("k", "depth", "seed"):
                cmd.add_argument("--" + key, type=int)
            cmd.add_argument("--config", type=Path, help="JSON configuration defaults")
        if name in ("run", "preview", "resume"):
            cmd.add_argument("--live", action="store_true", help="opt in to Codex CLI calls")
            cmd.add_argument("--model")
            cmd.add_argument("--effort", choices=["low", "medium", "high", "xhigh"])
        if name == "resume":
            cmd.add_argument("--approve", help="record explicit approval for identity changes")
        if name in ("run", "preview", "fork", "resume"):
            cmd.add_argument("--schedule", choices=["tokens", "rounds", "off"])
            cmd.add_argument("--levels", type=parse, help="JSON mapping from level to milestones")
            for key in ("history", "parallel", "context_bytes", "assignment_tokens"):
                cmd.add_argument("--" + key.replace("_", "-"), type=int)
        if name in ("run", "preview", "fork"):
            for key in ("rounds", "tokens", "wall", "evaluations", "reserve", "max_response", "min_samples"):
                cmd.add_argument("--" + key.replace("_", "-"), type=int)
            cmd.add_argument(
                "--prices", type=parse, help="JSON per-token input, cached_input and output prices"
            )
            cmd.add_argument("--cost", type=float)
            cmd.add_argument("--hard", action="store_true", help="interrupt active providers on a limit")
            cmd.add_argument("--completion-order", action="store_false", dest="ordered")
    return cli


def task_spec(path):
    if path is None:
        return demo(), None
    data = parse(path.read_text())
    checker = data.pop("checker", None)
    task = Task(**data)
    return task, External(path.parent / checker) if checker else None


def configuration(options):
    path = options.pop("config", None)
    defaults = parse(path.read_text()) if path else {}
    if not isinstance(defaults, dict) or "live" in defaults:
        raise ValueError("use the explicit --live switch")
    settings = defaults | options
    name = settings.pop("profile", "offline")
    if settings.get("live") and ("tokens" not in settings or not settings.get("model")):
        raise ValueError("live use requires explicit profile, model and token budget")
    return Config.profile(name, **settings)


def backend(config):
    if not config.live:
        return Scripted(config.seed, compact=config.profile_name == "lean")
    if not os.getenv("OPENAI_API_KEY"):
        raise ValueError("live use requires OPENAI_API_KEY in the environment")
    return Codex(config.model, config.effort)


def main(args):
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
    if command == "resume":
        store = Store(path)
        approval = options.pop("approve", None)
        with store.lock(shared=True):
            state = replay(store, incomplete=True, approve=approval)
        if state.cfg.live != options.pop("live", False):
            raise ValueError("resume requires the original mode and explicit live opt-in")
        config = Config(**(asdict(state.cfg) | options))
        task, scorer = task_spec(task_path) if task_path else (state.task, None)
        if config.live:
            print(encode(preview(config)), file=sys.stderr, flush=True)
        return Run.resume(
            path, config=config, task=task, scorer=scorer, provider=backend(config), approve=approval
        ).execute()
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
    task, scorer = task_spec(task_path)
    provider = backend(config)
    if config.live:
        print(encode(preview(config)), file=sys.stderr, flush=True)
        provider.preflight()
    return Run(path, config, task, provider, scorer=scorer).execute()


if __name__ == "__main__":
    cli = parser()
    try:
        print(encode(main(cli.parse_args())))
    except (ValueError, OSError, TypeError, KeyError, AttributeError, OverflowError) as error:
        cli.error(str(error))
