"""Structural validation of model responses, and the output schema of each role.

Only structure is checked. Length, line count and wording are never a reason to reject.
"""

ACTIONS = ("ignore", "adopt", "combine")
DIRECTION = ("representation", "construction", "improvement")


def text(value):
    """Normalize free text to one line. Anything that is not text becomes empty."""
    return " ".join(value.split()) if isinstance(value, str) else ""


def directions(data, count):
    rows = data.get("directions") if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) != count:
        raise ValueError(f"expected exactly {count} directions")
    keys = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != set(DIRECTION):
            raise ValueError("a direction has exactly representation, construction and improvement")
        if not all(text(row[name]) for name in DIRECTION):
            raise ValueError("a direction field is empty")
        key = tuple(text(row[name]).casefold() for name in DIRECTION)
        if key in keys:
            raise ValueError("two directions are identical")
        keys.add(key)
    return rows


def validate_decisions(data, batch):
    rows = data.get("decisions") if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) != len(batch):
        raise ValueError(f"expected one decision for each of the {len(batch)} slots")
    actions = {}
    combinations = 0
    for row in rows:
        slot = row.get("slot") if isinstance(row, dict) else None
        if not isinstance(slot, str) or slot not in batch:
            raise ValueError(f"unknown slot {slot!r}")
        if slot in actions:
            raise ValueError(f"slot {slot} has more than one decision")
        action = row.get("action")
        if action not in ACTIONS:
            raise ValueError(f"slot {slot} has no valid action")
        note = row.get("note")
        if action == "combine":
            if not text(note):
                raise ValueError(f"the combination on slot {slot} has no integration note")
            combinations += 1
        actions[slot] = dict(slot=slot, action=action, reason=text(row.get("reason")), note=note)
    if combinations > 1:
        raise ValueError("more than one combination")
    return actions


def schema(role):
    def obj(**props):
        return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}

    def array(items):
        return {"type": "array", "items": items}

    string = {"type": "string"}
    if role in ("root", "group"):
        return obj(directions=array(obj(representation=string, construction=string, improvement=string)))
    if role == "receiver":
        return obj(
            decisions=array(
                obj(
                    slot=string,
                    action={"type": "string", "enum": list(ACTIONS)},
                    reason=string,
                    note={"type": ["string", "null"]},
                )
            )
        )
    return obj(summary=string, change=string)
