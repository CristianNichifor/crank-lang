"""Checked, opt-in binding of a call's writable result."""

from pathlib import Path

from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import Fault, lex


def _binding_edit(program, source, diagnostic):
    name = diagnostic.token
    bindings = [node for node in nodes_of(program) if node.kind == "bind"
                and (node.token.start, node.token.end) == (name.start, name.end)]
    if len(bindings) != 1:
        return None
    binding, = bindings
    if not binding.attrs.get("mutable") or binding.attrs.get("type") is not None:
        return None
    init = binding.children[0]
    propagate = init.kind == "prefix" and init.value == "try"
    call = init.children[0] if propagate else init
    if call.kind != "call":
        return None
    head = call.children[0]
    if head.kind == "member":
        head = head.children[0]
    if head.kind != "name":
        return None
    # E170 also covers ordinary views and unhandled errors. Never introduce try.
    prefix = "mut try" if propagate else "mut"
    if not (diagnostic.hint or "").startswith(f"Write let {binding.value} = {prefix} before the call,"):
        return None
    start = init.token.start if propagate else head.token.start
    tokens, issues = lex(source[:start])
    if issues:
        return None
    code = [token for token in tokens if token.kind not in ("space", "nl", "comment", "eof")]
    if len(code) < 3:
        return None
    keyword, identifier, equal = code[-3:]
    if keyword.text != "mut" or identifier.start != name.start or equal.text != "=":
        return None
    return keyword.start, start, "let" + source[keyword.end:start] + "mut "


def writable_actions(server, params):
    from .lsp_server import path_from_uri

    requested = [d for d in (params.get("context") or {}).get("diagnostics", ())
                 if d.get("source") == "crank" and d.get("code") == "E170"]
    if len(requested) != 1:
        return []
    uri = params["textDocument"]["uri"]
    path = path_from_uri(uri)
    source = server.documents.get(path)
    if not source:
        return []
    analysis = server.analysis(path)
    found = analysis.grouped.get(path, ())
    if analysis.sources.get(path) != source or len(found) != 1 or found[0].code != "E170":
        return []
    diagnostic = found[0]
    lines = server.lines_of(analysis, path)
    current = server._diagnostic(lines, diagnostic, analysis)
    if any(requested[0].get(key) != current.get(key) for key in ("range", "message", "data")):
        return []
    selection = params.get("range")
    if selection is not None:
        start, end = (lines.offset(selection[key], server.encoding) for key in ("start", "end"))
        if not diagnostic.token.start <= start <= end <= diagnostic.token.end or server._range(lines, start, end) != selection:
            return []
    try:
        program = server.parse_cache.parse(Path(path), source)
        candidate = _binding_edit(program, source, diagnostic)
    except (Fault, RecursionError):
        return []
    if candidate is None:
        return []
    start, end, replacement = candidate
    edited = source[:start] + replacement + source[end:]
    checked = server.analyse_overlay(path, {**server.documents, path: edited})
    if checked is None or any(checked.grouped.values()):
        return []
    edit = {"range": server._range(lines, start, end), "newText": replacement}
    return [{"title": "Bind writable result with let", "kind": "quickfix", "diagnostics": [current],
             "edit": {"changes": {uri: [edit]}}}]
