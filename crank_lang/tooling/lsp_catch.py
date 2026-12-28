"""Shorten a catch block whose sole exit ignores the caught error."""

from pathlib import Path

from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import Fault, LEAVING, Parser, lex


def _candidate(source, start, end):
    # Keep comments in the token stream so that even a comment between
    # the bars or just inside a brace prevents replacing the handler.
    tokens, issues = lex(source)
    if issues:
        return
    code = [token for token in tokens if token.kind not in ("space", "nl")]
    for i, token in enumerate(code):
        if token.start > start:
            break
        if token.text != "catch" or i + 6 >= len(code):
            continue
        bar, binding, close, brace, leave = code[i + 1:i + 6]
        if (bar.text, binding.kind, close.text, brace.text) != ("|", "id", "|", "{") or leave.text not in LEAVING:
            continue
        for j in range(i + 6, len(code)):
            last = code[j]
            if last.kind in ("comment", "eof") or last.text in ("{", "catch"):
                break
            if last.text != "}":
                continue
            if end > last.end:
                break
            # A shorthand exit's operand may extend beyond the old block,
            # even over a newline. A bare jump can also acquire a label.
            after = next(code[k] for k in range(j + 1, len(code)) if code[k].kind != "comment")
            if after.text in Parser._CONTINUES:
                break
            if after.line == last.line and after.kind != "eof" and after.text not in ("}", ";", ")", "]", ","):
                break
            return token, binding, leave, last.end, source[leave.start:code[j - 1].end]


def catch_actions(server, params):
    from .lsp_server import LineIndex, path_from_uri

    selection = params.get("range")
    uri = params["textDocument"]["uri"]
    path = path_from_uri(uri)
    source = server.documents.get(path)
    if not selection or not source or "catch" not in source or "|" not in source:
        return []
    lines = LineIndex(source)
    start, end = (lines.offset(selection[key], server.encoding) for key in ("start", "end"))
    if start > end or server._range(lines, start, end) != selection:
        return []
    try:
        candidate = _candidate(source, start, end)
        if candidate is None:
            return []
        token, binding, leave, finish, statement = candidate
        # The parser marks unused bindings before the checker removes them.
        program = server.parse_cache.parse(Path(path), source)
    except (Fault, RecursionError):
        return []
    for node in nodes_of(program):
        if not node.attrs.get("catch_handler") or node.token.start != token.start:
            continue
        body = node.attrs["body"]
        if (len(body) != 2 or not body[0].attrs.get("unread") or body[0].token.start != binding.start
                or body[1].token.start != leave.start):
            return []
        analysis = server.analysis(path)
        if analysis.sources.get(path) != source or any(analysis.grouped.values()):
            return []
        replacement = "catch " + statement
        edited = source[:token.start] + replacement + source[finish:]
        checked = server.analyse_overlay(path, {**server.documents, path: edited})
        if checked is None or any(checked.grouped.values()):
            return []
        edit = {"range": server._range(lines, token.start, finish), "newText": replacement}
        return [{"title": "Simplify unused catch binding", "kind": "refactor.rewrite",
                 "edit": {"changes": {uri: [edit]}}}]
    return []
