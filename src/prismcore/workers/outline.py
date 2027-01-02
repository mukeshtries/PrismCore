"""An outline of code files, so that an agent opens only the lines it needs.

It is made in code from the file alone, without a model call, and the same file gives the same outline.
"""

import ast
import re
import warnings

# A shorter file is quicker to read than to describe.
SHORT = 2_000
WIDTH = 100
HEADINGS = 80
DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
BRACES = (".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".go", ".java", ".js", ".rs", ".ts")
OPENING = re.compile(r"^[^\s#/}{].*\{\s*$")


def python(text):
    """Each class and function: its depth, first line, last line and heading."""
    rows = []

    def visit(node, depth):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, DEFINITIONS):
                kind = "class" if isinstance(child, ast.ClassDef) else "def"
                rows.append((depth, child.lineno, child.end_lineno, f"{kind} {child.name}"))
                visit(child, depth + 1)
            else:
                visit(child, depth)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        visit(ast.parse(text), 0)
    return rows


def braces(text):
    """Each block that opens on a line of its own margin and ends with a brace there."""
    rows, lines = [], text.splitlines()
    for number, line in enumerate(lines, 1):
        if OPENING.match(line):
            end = next((n for n in range(number + 1, len(lines) + 1) if lines[n - 1].startswith("}")), number)
            rows.append((0, number, end, line.rstrip("{ \t")))
    return rows


def outline(files):
    """One entry per file: its length and, for longer code, where each part is."""
    out, seen = [], {}
    for name, text in files.items():
        if text in seen:
            out.append(f"- `{name}`: the same text as `{seen[text]}`")
            continue
        seen[text] = name
        out.append(f"- `{name}`: {len(text.splitlines())} lines, {len(text)} characters")
        if len(text) < SHORT:
            continue
        try:
            rows = python(text) if name.endswith(".py") else braces(text) if name.endswith(BRACES) else []
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            out.append("  - It does not parse, so its parts are not listed.")
            continue
        for depth, first, last, heading in rows[:HEADINGS]:
            out.append(f"{'  ' * (depth + 1)}- {first}-{last} {' '.join(heading.split())[:WIDTH]}")
        if len(rows) > HEADINGS:
            out.append(f"  - and {len(rows) - HEADINGS} more parts")
    return "\n".join(out)
