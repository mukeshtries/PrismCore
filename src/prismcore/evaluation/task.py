"""Data-only task definitions and the task file loader."""

import hashlib
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from math import isfinite
from pathlib import Path, PurePosixPath

from prismtrace.serialization import encode, parse

# Workspace directories the runtime fills. A task's own files may not use them.
RESERVED = ("context", "reference", "best", "offers")
# Files the runtime puts beside a candidate inside those directories.
RECORDS = ("record.json", "note.md", "idea.patch")
VARIABLE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")


def relative(path):
    """A normalized workspace path that cannot leave the workspace."""
    parts = PurePosixPath(path).parts if isinstance(path, str) else ()
    return (
        bool(parts)
        and not PurePosixPath(path).is_absolute()
        and ".." not in parts
        and "/".join(parts) == path
    )


def number(value, integer=False):
    kinds = (int,) if integer else (int, float)
    return type(value) in kinds and isfinite(value) and value > 0


def check_evaluator(spec):
    if not isinstance(spec, dict) or not {"entry", "files"} <= set(spec):
        raise ValueError("an evaluator needs an entry command and its files")
    if set(spec) - {"entry", "files", "toolchain", "check", "limits"}:
        raise ValueError("unknown evaluator setting")
    commands = [spec["entry"]] + ([spec["check"]] if spec.get("check") is not None else [])
    for command in commands:
        if not isinstance(command, list) or not command or not all(isinstance(x, str) and x for x in command):
            raise ValueError("an evaluator command is a nonempty list of strings")
    files = spec["files"]
    if (
        not isinstance(files, dict)
        or not files
        or not all(relative(k) and isinstance(v, str) for k, v in files.items())
    ):
        raise ValueError("evaluator files map relative names to digests")
    toolchain = spec.get("toolchain", [])
    if not isinstance(toolchain, list) or not all(isinstance(p, str) and os.path.isabs(p) for p in toolchain):
        raise ValueError("toolchain paths must be absolute")
    limits = spec.get("limits")
    if limits is not None and (
        not isinstance(limits, dict)
        or set(limits) != {"time", "cpu", "memory"}
        or not number(limits["time"])
        or not number(limits["cpu"])
        or not number(limits["memory"], integer=True)
    ):
        raise ValueError("limits need time and cpu in seconds and memory in bytes, per instance")


@dataclass(frozen=True)
class Task:
    public: str
    initial: str
    metric: str
    training: list
    heldout: list = field(default_factory=list)
    repeats: int = 1
    artifact: str = "candidate.txt"
    artifact_bytes: int | None = None
    support: dict = field(default_factory=dict)
    # The support files that belong to the task statement. None means the task does not say.
    statement: list | None = None
    evaluator: dict | None = None
    # A command an agent can run in its workspace. It prints the candidate's score as its last line.
    score: list | None = None

    def __post_init__(self):
        if (
            self.metric not in ("min", "max")
            or not isinstance(self.public, str)
            or not self.public.strip()
            or not isinstance(self.initial, str)
            or not isinstance(self.training, list)
            or not self.training
            or not isinstance(self.heldout, list)
            or not number(self.repeats, integer=True)
        ):
            raise ValueError("invalid task")
        if self.artifact_bytes is not None and not number(self.artifact_bytes, integer=True):
            raise ValueError("artifact_bytes must be a positive integer or unset")
        if not self.fits(self.initial):
            raise ValueError("the initial candidate exceeds the task's artifact size limit")
        names = [self.artifact, *self.support] if isinstance(self.support, dict) else [None]
        if (
            not all(relative(name) and PurePosixPath(name).parts[0] not in RESERVED for name in names)
            or any(a != b and b.startswith(a + "/") for a in names for b in names)
            or len(set(names)) != len(names)
            or self.artifact in RECORDS
            or not all(isinstance(text, str) for text in self.support.values())
        ):
            raise ValueError(
                f"artifact and support files need distinct relative paths outside {RESERVED}, "
                f"and the artifact may not be named {' or '.join(RECORDS)}"
            )
        if self.statement is not None and (
            not isinstance(self.statement, list)
            or not all(isinstance(name, str) and name in self.support for name in self.statement)
            or len(set(self.statement)) != len(self.statement)
        ):
            raise ValueError("statement must list distinct support files by name")
        if self.score is not None and (
            not isinstance(self.score, list)
            or not self.score
            or not all(isinstance(word, str) and word for word in self.score)
        ):
            raise ValueError("score must be a command, a nonempty list of strings")
        if self.evaluator is not None:
            check_evaluator(self.evaluator)
        encode(asdict(self))

    def fits(self, artifact):
        return self.artifact_bytes is None or len(artifact.encode()) <= self.artifact_bytes

    def check_statement(self):
        """Orchestrators have no tools, so the task must say which support files their prompt needs."""
        if self.support and self.statement is None:
            raise ValueError(
                "a run with orchestrators needs the task to declare in 'statement' which support files "
                f"belong to the task statement (an empty list means none): {', '.join(sorted(self.support))}"
            )

    @property
    def toolchain(self):
        return list((self.evaluator or {}).get("toolchain", []))

    def instances(self, split):
        if split == "training":
            return self.training
        if split == "heldout" and self.heldout:
            return self.heldout
        raise ValueError("unknown or empty split")


def demo():
    return Task(
        "Submit a JSON array of three integers in [-99,99]. Minimize mean L1 distance to the training targets using the per-coordinate errors.",
        "[0,0,0]",
        "min",
        [[6, 4, 2], [4, 6, 2], [5, 5, 3]],
        [[5, 4, 2]],
        artifact="candidate.json",
        artifact_bytes=65536,
    )


def load(path, environment=None):
    """Read a task file. Returns the task and, for a task with an evaluator, its source files.

    `${NAME}` is replaced from the environment in every string. A value of the form {"file": path}
    is replaced by that file's text, relative to the task file.
    """
    path = Path(path).resolve()
    interpreter = Path(sys.executable).resolve()
    variables = dict(PYTHON=str(interpreter), PYTHON_PREFIX=str(Path(sys.base_prefix).resolve()))
    variables |= os.environ if environment is None else environment

    def expand(value):
        if isinstance(value, str):

            def lookup(match):
                if match[1] not in variables:
                    raise ValueError(f"{path.name} needs the environment variable {match[1]}")
                return variables[match[1]]

            return VARIABLE.sub(lookup, value)
        if isinstance(value, list):
            return [expand(item) for item in value]
        if isinstance(value, dict):
            return {key: expand(item) for key, item in value.items()}
        return value

    def text(value):
        if isinstance(value, dict) and set(value) == {"file"}:
            return (path.parent / value["file"]).read_text()
        return value

    data = expand(parse(path.read_text()))
    if not isinstance(data, dict):
        raise ValueError("a task file holds one JSON object")
    for name in ("public", "initial"):
        if name in data:
            data[name] = text(data[name])
    if isinstance(data.get("support"), dict):
        data["support"] = {name: text(value) for name, value in data["support"].items()}
    sources = None
    if data.get("evaluator") is not None:
        spec = data["evaluator"]
        if not isinstance(spec, dict) or not isinstance(spec.get("files"), dict):
            raise ValueError("an evaluator needs an entry command and its files")
        sources = {name: (path.parent / source).resolve() for name, source in spec["files"].items()}
        spec["files"] = {name: hashlib.sha256(p.read_bytes()).hexdigest() for name, p in sources.items()}
    return Task(**data), sources
