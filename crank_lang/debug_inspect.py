"""Read typed local paths from a paused frame or a captured C-layout snapshot."""
import re

from crank_lang.integer_types import LANGUAGE_INTEGERS


def describe_types(program):
    """Keep compiler imports out of the debugger's embedded Python."""
    from crank_lang.frontend.error_handlers import shown_name
    from crank_lang.frontend.frontend import NICHE_EMPTY, niche_tag

    result = {}
    for key, record in program.records.items():
        if record.kind not in ("type", "enum"):
            continue
        info = result[key] = {"name": shown_name(record)}
        members = [(field.value, str(field.attrs["type"])) for field in record.children]
        if record.kind == "enum":
            info["variants"] = members
            if tag := niche_tag(record):
                info.update(niche=tag, empty=NICHE_EMPTY)
        else:
            info["fields"] = dict(members)
    return result


def _missing(value):
    return value is None or getattr(value, "is_optimized_out", False)


def _member(value, key):
    if _missing(value):
        return None
    try:
        return value[key]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"missing debug field {key}") from exc


def _sizes(ty):
    if ty.startswith(("Buffer(", "Slab(")) or ty == "ByteBuilder":
        return ("len", "capacity")
    if ty.startswith("[]") or ty == "str":
        return ("len",)
    return ()


def _variant(info, tag):
    variants = info["variants"]
    if not 1 <= tag <= len(variants):
        raise ValueError(f"invalid tag {tag} for {info['name']}")
    return variants[tag - 1]


def element_type(ty):
    """The element of a view, a buffer or a fixed array, else None."""
    match = re.fullmatch(r"\[\d*\](.+)|Buffer\((.+)\)", ty)
    return match and (match[1] or match[2])


def inspect_value(expression, lookup, types):
    """lookup(name) returns (str(Ty), gdb.Value or nested mapping or None).

    Validate the entire path before asking for a local. Never pass user text
    to a debugger expression evaluator, even for an unknown name.
    """
    parts = expression.strip().split(".")
    if not all(re.fullmatch(r"[a-zA-Z_]\w*", part, re.ASCII) for part in parts):
        raise ValueError("expected a local name or field path")
    ty, value = lookup(parts[0])
    for name in parts[1:]:
        fields = types.get(ty, {}).get("fields", {})
        if name in fields:
            ty, value = fields[name], _member(value, "f_" + name)
        elif name in _sizes(ty):
            ty, value = "usize", _member(value, name)
        else:
            raise ValueError(f"no field {name} on {ty}")
    display = re.sub(r"@data_\d+|\bm\d+__\w+", lambda m: types.get(m[0], {}).get("name", m[0]), ty)
    return f"{display} = {render_value(ty, value, types)}"


def render_value(ty, value, types, contents=None):
    """The text of one value. contents(type, value, render) may read what a view points to; the default never does."""
    remaining = 128

    def render(t, v, depth=0):
        nonlocal remaining
        remaining -= 1
        if _missing(v):
            return "<optimized out>"
        if depth >= 16:
            return "..."
        if contents is not None and (shown := contents(t, v, lambda t, v: render(t, v, depth + 1))) is not None:
            return shown
        info = types.get(t, {})
        if "variants" in info:
            niche = info.get("niche")
            if niche:
                word = _member(_member(v, "payload"), f"v_{niche}")
                if _missing(word):
                    return "<optimized out>"
                tag = 3 - niche if int(word) == info["empty"] else niche
            else:
                word = _member(v, "tag")
                if _missing(word):
                    return "<optimized out>"
                tag = int(word)
            name, payload = _variant(info, tag)
            if payload == "void":
                return name
            held = _member(_member(v, "payload"), f"v_{tag}")
            return f"{name}({render(payload, held, depth + 1)})"
        error, separator, success = t.partition("!")
        if separator and "variants" in types.get(error, {}):
            code = _member(v, "failed")
            if _missing(code):
                return "<optimized out>"
            if int(code):
                enum = types[error]
                return enum["name"] + "." + _variant(enum, int(code))[0]
            if success == "void":
                return "success"
            return render(success, _member(v, "value"), depth + 1)
        if "fields" in info or _sizes(t):
            fields = info.get("fields")
            entries = []
            for name in fields if fields is not None else _sizes(t):
                if remaining <= 0:
                    entries.append("...")
                    break
                field, key = (fields[name], "f_" + name) if fields is not None else ("usize", name)
                entries.append(name + ": " + render(field, _member(v, key), depth + 1))
            return "{ " + ", ".join(entries) + " }"
        if t in LANGUAGE_INTEGERS or t.startswith("Id("):
            return str(int(v))
        if t in ("f32", "f64"):
            return str(float(v))
        if t == "bool":
            return "true" if int(v) else "false"
        if t == "task.Executor":
            return {0: "sequential", 1: "parallel"}.get(int(v), "<unknown executor>")
        if t == "task.Cancel":
            state = int(v)
            if state >= 4:
                return "deadline armed"
            return {0: "running", 1: "cancelled", 2: "deadline exceeded"}.get(state, "<unknown state>")
        return "<opaque>"

    return render(ty, value)
