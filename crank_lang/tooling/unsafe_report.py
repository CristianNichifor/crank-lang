"""crank report unsafe: every unsafe block and every extern "C" declaration of a program.

The list is read from the checked source of every module the entry file imports,
so code that no call reaches is listed too. Each place names the library that
owns its file and the line of [permissions] that allows it; E410 refuses the
ones that are reached without one.
"""
import json
import os
import sys

from crank_lang.frontend.frontend import Node

SCHEMA = "crank.unsafe_report"
BUNDLED = "bundled with the compiler; counts for the code that calls it"


def _unsafe_blocks(node, found):
    pending = [node]
    while pending:
        node = pending.pop()
        if isinstance(node, Node):
            if node.kind == "unsafe": found.append(node)
            pending.extend(node.children)
            pending.extend(node.attrs.values())
        elif isinstance(node, (list, tuple)): pending.extend(node)
        elif isinstance(node, dict): pending.extend(node.values())


def collect(checker):
    """The report of a checked program, as the --json form prints it."""
    from crank_lang.frontend.modules import source_libraries
    from crank_lang.semantics.host_uses import UNOWNED
    libraries = source_libraries(checker)
    permissions = getattr(checker, "permissions", None)
    limits = None if permissions is None else dict(permissions.limits)
    places = {}

    def add(kind, node, name=None):
        token = node.token
        file = getattr(token, "file", "") or ""
        owner = libraries.owner(file)
        if owner is None:
            package = os.path.basename(os.path.dirname(file))
            allowed, permission = True, BUNDLED
        elif owner == UNOWNED: package, allowed, permission = owner, limits is None, None
        elif limits is None: package, allowed, permission = owner, True, None
        else:
            package, listed = owner, limits.get(owner)
            allowed = kind in (listed or ())
            permission = None if listed is None else f"{owner} = [" + ", ".join(f'"{use}"' for use in listed) + "]"
        entry = {"package": package, "file": file, "line": token.line, "column": token.col, "kind": kind,
                 "allowed": allowed, "permission": permission}
        if name is not None: entry["symbol"] = name
        places[file, token.line, token.col, kind] = entry

    for declaration in checker.program.children:
        attrs = declaration.attrs
        if attrs.get("foreign") and not attrs.get("export") and not attrs.get("callback"):
            add("extern", declaration, attrs.get("c_symbol"))
        blocks = []
        _unsafe_blocks(declaration, blocks)
        for block in blocks: add("unsafe", block)
    return {"schema": SCHEMA, "version": 1, "permissions": None if permissions is None else permissions.config,
            "places": [places[key] for key in sorted(places)]}


def render(report, base=None):
    """The plain text form: one line per place, then the totals."""
    base = base or os.getcwd()
    lines = []
    for place in report["places"]:
        if place["permission"] is not None and place["allowed"]: reason = "allowed by " + place["permission"]
        elif report["permissions"] is None: reason = "no [permissions] table limits it"
        elif place["permission"] is None: reason = f"not allowed: {place['package']} has no line in [permissions]"
        else: reason = f"not allowed: {place['permission']}"
        what = place["kind"] + (f" {place['symbol']}" if "symbol" in place else "")
        lines.append(f"{place['package']}  {os.path.relpath(place['file'], base)}:{place['line']}  {what}  {reason}")
    count = {kind: sum(place["kind"] == kind for place in report["places"]) for kind in ("unsafe", "extern")}
    refused = sum(not place["allowed"] for place in report["places"])
    table = report["permissions"] or "none"
    lines.append(f"{count['unsafe']} unsafe, {count['extern']} extern, {refused} not allowed; [permissions]: {table}")
    return "\n".join(lines)


def report_unsafe(file, *, as_json=False, target=None):
    """Print the report of the program at file; 1 when the program does not check."""
    from crank_lang.frontend.modules import compile_path
    _, checker, diagnostics, _ = compile_path(file, target=target)
    if diagnostics:
        source = open(file).read()
        for diagnostic in diagnostics: print(diagnostic.render(source, file), file=sys.stderr)
        return 1
    report = collect(checker)
    print(json.dumps(report, indent=2, sort_keys=True) if as_json else render(report))
    return 0
