"""Command-line interface: rebuild stage files or print a diagnostic summary of a run."""

import argparse
from pathlib import Path

from .serialization import encode
from .stages import format_summary, summarize, write
from .storage import Store


def main(argv=None):
    cli = argparse.ArgumentParser(
        prog="prismtrace", description="Stage files and diagnostic summaries of a PrismCore run"
    )
    actions = cli.add_subparsers(dest="command", required=True)
    report = actions.add_parser("report", help="rebuild the stage files of a run")
    report.add_argument("run", type=Path)
    summary = actions.add_parser("summary", help="print a one-screen diagnostic summary of a run")
    summary.add_argument("run", type=Path)
    summary.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    args = cli.parse_args(argv)
    try:
        with Store(args.run).lock(shared=True):
            if args.command == "report":
                print(encode(dict(written=write(args.run))))
            else:
                data = summarize(args.run)
                print(encode(data) if args.json else format_summary(data))
    except (ValueError, OSError, KeyError, TypeError) as problem:
        cli.error(f"{type(problem).__name__}: {problem}")
