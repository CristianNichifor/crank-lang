"""crank report unsafe: every unsafe block, C declaration and linked native input of a program.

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


NO_PERMISSION = "needs no permission"
# What each kind of place needs from [permissions]; None for what no list limits.
NEEDS = {"unsafe": "unsafe", "extern": "extern", "callback": "extern", "export": None,
         "foreign-object": "extern", "foreign-bitcode": "extern", "link-library": "extern"}


def collect(checker, linked=()):
    """The report of a checked program, as the --json form prints it.

    linked holds (option, name) for each native input of the build, which runs code without a call in the program."""
    from crank_lang.frontend.modules import PROJECT_COLLECTION, source_libraries
    from crank_lang.semantics.host_uses import UNOWNED
    libraries = source_libraries(checker)
    permissions = getattr(checker, "permissions", None)
    limits = None if permissions is None else dict(permissions.limits)
    places = {}

    def add(kind, node, name=None, linked_file=None, library=None):
        token = None if node is None else node.token
        file = linked_file or getattr(token, "file", "") or ""
        line, column = (0, 0) if token is None else (token.line, token.col)
        owner = library or (PROJECT_COLLECTION if token is None else libraries.owner(file))
        if NEEDS[kind] is None: package, allowed, permission = owner or os.path.basename(os.path.dirname(file)), True, NO_PERMISSION
        elif owner is None:
            package = os.path.basename(os.path.dirname(file))
            allowed, permission = True, BUNDLED
        elif owner == UNOWNED: package, allowed, permission = owner, limits is None, None
        elif limits is None: package, allowed, permission = owner, True, None
        else:
            package, listed = owner, limits.get(owner)
            allowed = NEEDS[kind] in (listed or ())
            permission = None if listed is None else f"{owner} = [" + ", ".join(f'"{use}"' for use in listed) + "]"
        entry = {"package": package, "file": file, "line": line, "column": column, "kind": kind,
                 "allowed": allowed, "permission": permission}
        if name is not None: entry["symbol"] = name
        places[file, line, column, kind, package] = entry

    for declaration in checker.program.children:
        attrs = declaration.attrs
        if attrs.get("foreign"): add("callback" if attrs.get("callback") else "extern", declaration, attrs.get("c_symbol"))
        elif attrs.get("c_export"): add("export", declaration, attrs["c_export"])
        blocks = []
        _unsafe_blocks(declaration, blocks)
        for block in blocks: add("unsafe", block)
    for option, name in linked: add(option.lstrip("-"), None, linked_file=name)
    for library in getattr(checker, "c_inputs", ()):
        for system in library.inputs.systems: add("link-library", None, linked_file=system.name, library=library.name)
        for file in library.inputs.files: add("foreign-object", None, linked_file=f"{library.name}:{file.path}", library=library.name)
    return {"schema": SCHEMA, "version": 1, "permissions": None if permissions is None else permissions.config,
            "places": [places[key] for key in sorted(places)]}


def render(report, base=None):
    """The plain text form: one line per place, then the totals."""
    base = base or os.getcwd()
    lines = []
    for place in report["places"]:
        if place["permission"] == NO_PERMISSION: reason = NO_PERMISSION
        elif place["permission"] is not None and place["allowed"]: reason = "allowed by " + place["permission"]
        elif report["permissions"] is None: reason = "no [permissions] table limits it"
        elif place["permission"] is None: reason = f"not allowed: {place['package']} has no line in [permissions]"
        else: reason = f"not allowed: {place['permission']}"
        what = place["kind"] + (f" {place['symbol']}" if "symbol" in place else "")
        file = place["file"]
        if place["line"]:
            try:
                file = os.path.relpath(file, base)
            except ValueError:
                # Windows cannot make a path relative to another drive.
                pass
            where = f"{file}:{place['line']}"
        else:
            where = f"--{place['kind']} {file}"
        lines.append(f"{place['package']}  {where}  {what if place['line'] else 'linked'}  {reason}")
    count = {kind: sum(NEEDS[place["kind"]] == kind for place in report["places"]) for kind in ("unsafe", "extern")}
    refused = sum(not place["allowed"] for place in report["places"])
    table = report["permissions"] or "none"
    exports = sum(place["kind"] == "export" for place in report["places"])
    lines.append(f"{count['unsafe']} unsafe, {count['extern']} extern, {exports} export, {refused} not allowed; [permissions]: {table}")
    return "\n".join(lines)


def report_unsafe(file, *, as_json=False, target=None, linked=(), check=False):
    """Print the report of the program at file; 1 when the program does not check,
    and with check also when [permissions] does not allow a place."""
    from crank_lang.frontend.modules import compile_path
    _, checker, diagnostics, _ = compile_path(file, target=target)
    if diagnostics:
        source = open(file).read()
        for diagnostic in diagnostics: print(diagnostic.render(source, file), file=sys.stderr)
        return 1
    report = collect(checker, linked)
    print(json.dumps(report, indent=2, sort_keys=True) if as_json else render(report))
    return 1 if check and not all(place["allowed"] for place in report["places"]) else 0
