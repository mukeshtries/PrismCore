"""Response validation and output schemas for each role."""


def fields(data, names):
    if type(data) is not dict or set(data) != set(names):
        raise ValueError("unexpected fields")


def line(value):
    if not isinstance(value, str) or not value.strip() or len(value.splitlines()) != 1 or len(value) > 512:
        raise ValueError("expected a concise nonempty line")
    return value.strip()


def directions(data, count):
    fields(data, ["directions"])
    rows = data["directions"]
    if type(rows) is not list or len(rows) != count:
        raise ValueError("wrong direction count")
    keys = set()
    for row in rows:
        fields(row, ["representation", "construction", "improvement"])
        key = tuple(line(row[k]).casefold() for k in sorted(row))
        if key in keys:
            raise ValueError("duplicate direction")
        keys.add(key)
    return rows


def validate_decisions(data, batch):
    fields(data, ["decisions"])
    rows = data["decisions"]
    if type(rows) is not list or len(rows) != len(batch):
        raise ValueError("wrong slot count")
    actions = {}
    combinations = 0
    for row in rows:
        fields(row, ["slot", "action", "reason", "note"])
        slot = line(row["slot"])
        if slot not in batch or slot in actions or row["action"] not in ("adopt", "ignore", "combine"):
            raise ValueError("invalid slot or action")
        line(row["reason"])
        if row["action"] == "combine":
            line(row["note"])
            combinations += 1
        elif row["note"] is not None:
            raise ValueError("unexpected integration note")
        actions[slot] = row
    if combinations > 1:
        raise ValueError("multiple combinations")
    return actions


def proposal(data, parent, text):
    fields(data, ["artifact", "edit", "summary", "change"])
    line(data["summary"])
    line(data["change"])
    artifact, edit = data["artifact"], data["edit"]
    if (artifact is None) == (edit is None):
        raise ValueError("provide one artifact or edit")
    if edit is not None:
        fields(edit, ["parent", "replacements"])
        changes = edit["replacements"]
        if edit["parent"] != parent or not isinstance(changes, list) or not 1 <= len(changes) <= 64:
            raise ValueError("wrong edit base or count")
        artifact = text
        for change in changes:
            fields(change, ["old", "new"])
            old, new = change["old"], change["new"]
            if (
                not isinstance(old, str)
                or not old
                or not isinstance(new, str)
                or artifact.count(old) != 1
                or artifact.find(old) != artifact.rfind(old)
            ):
                raise ValueError("edit must identify one exact match")
            artifact = artifact.replace(old, new, 1)
    if not isinstance(artifact, str) or not artifact.strip() or len(artifact.encode()) > 65536:
        raise ValueError("invalid artifact")
    return artifact


def schema(role):
    def obj(**props):
        return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}

    def array(items):
        return {"type": "array", "items": items}

    string = {"type": "string"}
    optional = {"type": ["string", "null"]}
    if role in ("root", "group"):
        return obj(directions=array(obj(representation=string, construction=string, improvement=string)))
    if role == "receiver":
        return obj(
            decisions=array(
                obj(
                    slot=string,
                    action={"type": "string", "enum": ["ignore", "adopt", "combine"]},
                    reason=string,
                    note=optional,
                )
            )
        )
    edit = obj(parent=string, replacements=array(obj(old=string, new=string)))
    return obj(artifact=optional, edit={"anyOf": [edit, {"type": "null"}]}, summary=string, change=string)
