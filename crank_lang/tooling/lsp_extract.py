"""Extract a selected scalar expression without reordering earlier operations."""

import re

from crank_lang.frontend.frontend import NUMBERS


def _shape(node, name=None, replacement=None):
    """Compare the typed tree before and after substituting the new local."""
    ty = node.attrs.get("resolved")
    if ty is None or (ty.name not in NUMBERS and ty.name != "bool"):
        return None
    if node.kind == "name" and node.value == name:
        return replacement if replacement and replacement[0] == ty else None
    if node.kind in ("name", "literal"):
        return ty, node.kind, node.value
    if node.kind != "binary":
        return None
    parts = tuple(_shape(child, name, replacement) for child in node.children)
    if None not in parts:
        return ty, node.value, parts


def _selected(root, source, start, end):
    # Only the left operand runs first and unconditionally. This also keeps
    # a checked operation from crossing another possible overflow or trap.
    first = root
    while first.kind == "binary":
        first = first.children[0]
    if first.token.start < start or source[start:first.token.start].strip(" (\t"):
        return None
    while root.kind == "binary":
        last = root.children[1]
        while last.kind == "binary":
            last = last.children[1]
        if last.token.end <= end:
            return root if not source[last.token.end:end].strip(" )\t") else None
        root = root.children[0]


def extract_actions(server, params):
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
    start, end = (lines.offset(selection[key], server.encoding) for key in ("start", "end"))
    if start >= end or server._range(lines, start, end) != selection or "\n" in source[start:end]:
        return []
    line = source.rfind("\n", 0, start) + 1
    indent = re.match(r"[ \t]*", source[line:]).group()
    offset = line + len(indent)
    for fn in analysis.program.children:
        if fn.kind not in ("fn", "test") or fn.token.file != path:
            continue
        for stmt in fn.children:
            if stmt.kind not in ("bind", "return") or not stmt.children or not offset <= stmt.token.start < start:
                continue
            if stmt.kind == "bind" and not re.fullmatch(r"(let|mut)[ \t]+", source[offset:stmt.token.start]):
                continue
            if stmt.kind == "return" and stmt.token.start != offset:
                continue
            root = stmt.children[0]
            before = _shape(root)
            if before is None:
                continue
            chosen = _selected(root, source, start, end)
            if chosen is None or (chosen is root and stmt.kind == "bind"):
                continue
            used = set(re.findall(r"\w+", source))
            name, number = "extracted", 0
            while name in used:
                number += 1
                name = f"extracted{number}"
            newline = "\r\n" if "\r\n" in source else "\n"
            binding = f"let {name}: {chosen.attrs['resolved'].name} = {source[start:end]}"
            text = binding + newline + indent + source[offset:start] + name
            edited = source[:offset] + text + source[end:]
            checked = server.analyse_overlay(path, {**server.documents, path: edited})
            if checked is None or any(checked.grouped.values()):
                return []
            if not _preserves_tree(checked.program, fn, stmt, name, before):
                return []
            edit = {"range": server._range(lines, offset, end), "newText": text}
            return [{"title": f"Extract variable '{name}'", "kind": "refactor.extract",
                     "edit": {"changes": {uri: [edit]}}}]
    return []


def _preserves_tree(program, fn, stmt, name, before):
    for item in program.children:
        if item.token.file != fn.token.file or item.kind != fn.kind or item.token.start != fn.token.start:
            continue
        for local, use in zip(item.children, item.children[1:]):
            if local.kind == "bind" and local.value == name and use.kind == stmt.kind and use.children:
                return _shape(use.children[0], name, _shape(local.children[0])) == before
    return False
