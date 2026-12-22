"""Extract a whole scalar initializer or return value to a private function."""

import re

from .lsp_extract import _selected, _shape


def _inputs(fn, index, root):
    """Read each plain local once in first-use order. Never eager-load a conditional operand."""
    available = {p.value: p.attrs["type"] for p in fn.attrs["params"]
                 if not any(p.attrs.get(k) for k in ("mutable", "readonly", "comptime"))}
    for stmt in fn.children[:index]:
        if stmt.kind == "bind" and stmt.children:
            available[stmt.value] = stmt.attrs.get("resolved")
    args = {}
    pending = [root]
    while pending:
        node = pending.pop()
        if node.kind == "name":
            if available.get(node.value) != node.attrs["resolved"]:
                return None
            args[node.value] = node.attrs["resolved"]
        elif node.kind == "binary":
            if node.value in ("and", "or"):
                return None
            pending.extend(reversed(node.children))
    return args


def _preserved(program, fn, index, name, args, before, helper_start):
    original = helper = None
    for item in program.children:
        if item.kind != "fn" or item.token.file != fn.token.file:
            continue
        if item.token.start == fn.token.start:
            original = item
        if item.token.start == helper_start and item.value == name:
            helper = item
    if not helper or not original or len(original.children) != len(fn.children):
        return False
    if len(helper.children) != 1 or helper.children[0].kind != "return":
        return False
    if [(p.value, p.attrs["type"]) for p in helper.attrs["params"]] != list(args.items()):
        return False
    stmt = original.children[index]
    if stmt.kind != fn.children[index].kind or not stmt.children:
        return False
    call = stmt.children[0]
    return (call.kind == "call" and call.attrs.get("resolved") == before[0]
            and call.children[0].value == name
            and [_shape(arg) for arg in call.children[1:]] == [(ty, "name", key) for key, ty in args.items()]
            and _shape(helper.children[0].children[0]) == before)


def function_actions(server, params):
    from .lsp_server import path_from_uri

    selection = params.get("range")
    if not selection or selection["start"] == selection["end"]:
        return []
    uri = params["textDocument"]["uri"]
    path = path_from_uri(uri)
    source = server.documents.get(path)
    if source is None:
        return []
    analysis = server.analysis(path)
    if analysis.program is None or analysis.sources.get(path) != source or any(analysis.grouped.values()):
        return []
    lines = analysis.line_index(path)
    start, end = (lines.offset(selection[k], server.encoding) for k in ("start", "end"))
    if start >= end or server._range(lines, start, end) != selection or "\n" in source[start:end]:
        return []
    for fn in analysis.program.children:
        if fn.kind != "fn" or fn.token.file != path or fn.token.start >= start:
            continue
        for index, stmt in enumerate(fn.children):
            if stmt.kind not in ("return", "bind") or not stmt.children or stmt.token.start >= start:
                continue
            root = stmt.children[0]
            if root.kind != "binary" or _selected(root, source, start, end) is not root:
                continue
            before = _shape(root)
            if before is None:
                continue
            args = _inputs(fn, index, root)
            if not args:
                return []
            name = "extracted_fn"
            words = set(re.findall(r"\w+", source))
            suffix = 0
            while name in words:
                suffix += 1
                name = f"extracted_fn{suffix}"
            newline = "\r\n" if "\r\n" in source else "\n"
            signature = ", ".join(f"{key}: {ty.name}" for key, ty in args.items())
            helper = (f"fn {name}({signature}) -> {before[0].name} {{{newline}"
                      f"    return {source[start:end]}{newline}}}{newline}")
            call = f"{name}({', '.join(args)})"
            prefix = newline if source.endswith("\n") else newline * 2
            head = source[:start] + call + source[end:] + prefix
            checked = server.analyse_overlay(path, {**server.documents, path: head + helper})
            if checked is None or any(checked.grouped.values()):
                return []
            if not _preserved(checked.program, fn, index, name, args, before, len(head)):
                return []
            edits = [{"range": selection, "newText": call},
                     {"range": server._range(lines, len(source), len(source)), "newText": prefix + helper}]
            return [{"title": f"Extract function '{name}'", "kind": "refactor.extract",
                     "edit": {"changes": {uri: edits}}}]
    return []
