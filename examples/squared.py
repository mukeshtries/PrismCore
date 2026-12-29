"""Trusted driver for inert data. The candidate is parsed as JSON and never executed,
so the task declares no limits and no sandboxed child is needed."""

import json
import sys

request = json.load(sys.stdin)
try:
    values = json.loads(request["artifact"])
    valid = (
        isinstance(values, list)
        and len(values) == 2
        and all(type(v) is int and -99 <= v <= 99 for v in values)
    )
except (ValueError, RecursionError):
    valid = False

rows = []
for target in request["instances"]:
    if not valid:
        rows.append(dict(status="wrong_answer", score=None, feedback="Expected two integers"))
        continue
    errors = [a - b for a, b in zip(target, values, strict=True)]
    rows.append(dict(status="ok", score=sum(n * n for n in errors), feedback={"errors": errors}))
score = sum(row["score"] for row in rows) / len(rows) if valid else None
print(json.dumps(dict(status="ok" if valid else "wrong_answer", score=score, feedback=rows)))
