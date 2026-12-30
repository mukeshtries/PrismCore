"""Command-line interface: rebuild the stage files of a finished, paused or killed run."""

import argparse
from pathlib import Path

from .serialization import encode
from .stages import write
from .storage import Store


def main(argv=None):
    cli = argparse.ArgumentParser(prog="prismtrace", description="Stage files of a PrismCore run")
    actions = cli.add_subparsers(dest="command", required=True)
    report = actions.add_parser("report", help="rebuild the stage files of a run")
    report.add_argument("run", type=Path)
    args = cli.parse_args(argv)
    try:
        with Store(args.run).lock(shared=True):
            print(encode(dict(written=write(args.run))))
    except (ValueError, OSError, KeyError, TypeError) as problem:
        cli.error(f"{type(problem).__name__}: {problem}")
