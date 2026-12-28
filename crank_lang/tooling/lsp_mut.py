"""Offer checked changes to mut on a bare call argument."""

from pathlib import Path

from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import Fault


def mut_actions(server, params):
    from .lsp_server import path_from_uri

    requested = [d for d in (params.get("context") or {}).get("diagnostics", ())
                 if d.get("source") == "crank" and d.get("code") == "E111"]
    if not requested:
        return []
    uri = params["textDocument"]["uri"]
    path = path_from_uri(uri)
    source = server.documents.get(path)
    if not source:
        return []
    analysis = server.analysis(path)
    found = analysis.grouped.get(path, ())
    if analysis.sources.get(path) != source or len(found) != 1:
        return []
    diagnostic = found[0]
    # E111 also covers aliases and intrinsics without a named parameter.
    if diagnostic.code != "E111" or not diagnostic.message.startswith("Parameter "):
        return []
    remove = diagnostic.message.endswith(" does not accept an explicit mut argument")
    if not remove and not diagnostic.message.endswith(" requires an explicit mut argument"):
        return []
    lines = server.lines_of(analysis, path)
    current = server._diagnostic(lines, diagnostic, analysis)
    if not any(d.get("range") == current["range"] and d.get("message") == current["message"]
               for d in requested):
        return []
    token = diagnostic.token
    selection = params.get("range")
    if selection is not None:
        start, end = (lines.offset(selection[key], server.encoding) for key in ("start", "end"))
        if not token.start <= start <= end <= token.end or server._range(lines, start, end) != selection:
            return []
    # Check the original syntax, before specialization or lowering rewrites arguments.
    try:
        program = server.parse_cache.parse(Path(path), source)
        arg = next((arg for node in nodes_of(program) if node.kind == "call" for arg in node.children[1:]
                    if arg.token.start == token.start and arg.token.end == token.end), None)
        if arg is None:
            return []
    except (Fault, RecursionError):
        return []
    if remove:
        if (arg.kind != "prefix" or arg.value != "mut" or arg.children[0].kind != "name"
                or analysis.index is None or not analysis.index.removable_mut.get((path, token.start))):
            return []
        end = arg.children[0].token.start
        gap = source[token.end:end]
        if not gap or gap.strip(" \t"):
            return []
        title, replacement = "Remove mut from argument", ""
    else:
        if arg.kind != "name":
            return []
        title, replacement, end = "Add mut to argument", "mut ", token.start
    edited = source[:token.start] + replacement + source[end:]
    checked = server.analyse_overlay(path, {**server.documents, path: edited})
    if checked is None or any(checked.grouped.values()):
        return []
    edit = {"range": server._range(lines, token.start, end), "newText": replacement}
    return [{"title": title, "kind": "quickfix", "diagnostics": [current],
             "edit": {"changes": {uri: [edit]}}}]
