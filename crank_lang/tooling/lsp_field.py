"""Checked repairs for field names and missing reference borrows."""
from pathlib import Path

from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import Fault, lex


def _one_typo(old, new):
    """One insertion, deletion, substitution or adjacent transposition."""
    if len(old) > len(new):
        old, new = new, old
    if len(new) - len(old) > 1 or old == new:
        return False
    at = next((i for i, c in enumerate(old) if c != new[i]), len(old))
    if len(old) < len(new):
        return old[at:] == new[at + 1:]
    return (old[at + 1:] == new[at + 1:] or
            old[at:at + 2] == new[at:at + 2][::-1] and old[at + 2:] == new[at + 2:])


def _borrow_edit(program, issue, source):
    """Insert ref at the start of the named place, even for an indexed member."""
    for node in nodes_of(program):
        if node.kind != "record":
            continue
        for field, value in node.attrs["fields"].items():
            if (value.token.start, value.token.end) != (issue.token.start, issue.token.end):
                continue
            # E714 also covers slice fields, where ref is not a repair.
            if issue.message != f"Reference field {field} must borrow a named place with ref":
                continue
            place = value
            while place.kind in ("member", "index"):
                place = place.children[0]
            if place.kind != "name" or place.token.kind != "id":
                return None
            start = place.token.start
            # Distinguish item from item: item without consuming comments.
            tokens, faults = lex(source[:start])
            if faults:
                return None
            before = next((t.text for t in reversed(tokens)
                           if t.kind not in ("space", "nl", "comment", "eof")), None)
            if before == ":":
                return start, "ref "
            if before in ("{", ",") and value.kind == "name" and value.value == field:
                return start, f"{field}: ref "
    return None


def field_actions(server, params):
    from .lsp_server import _SUGGESTION, path_from_uri

    requested = [d for d in (params.get("context") or {}).get("diagnostics", ())
                 if d.get("source") == "crank" and d.get("code") in ("E107", "E714")]
    if not requested:
        return []
    uri = params["textDocument"]["uri"]
    path = path_from_uri(uri)
    source = server.documents.get(path)
    if not source:
        return []
    analysis = server.analysis(path)
    found = analysis.grouped.get(path, ())
    if analysis.sources.get(path) != source or len(found) != 1 or found[0].code not in ("E107", "E714"):
        return []
    issue = found[0]
    lines = server.lines_of(analysis, path)
    current = server._diagnostic(lines, issue, analysis)
    if not any(d.get("code") == issue.code and d.get("range") == current["range"]
               and d.get("message") == current["message"] for d in requested):
        return []
    token = issue.token
    selection = params.get("range")
    if selection is not None:
        start, end = (lines.offset(selection[key], server.encoding) for key in ("start", "end"))
        if not token.start <= start <= end <= token.end or server._range(lines, start, end) != selection:
            return []
    if issue.code == "E107":
        # missing_field emits this form only for one close visible spelling.
        suggestion = _SUGGESTION.fullmatch(issue.hint or "")
        if not suggestion or not _one_typo(token.text, suggestion.group(1)):
            return []
    try:
        program = server.parse_cache.parse(Path(path), source)
        if issue.code == "E714":
            borrow = _borrow_edit(program, issue, source)
            if borrow is None:
                return []
            start, replacement = borrow
            end, title = start, "Borrow field value with ref"
        else:
            start, end = token.start, token.end
            if not any(n.kind == "member" and n.value == token.text and (n.token.start, n.token.end) == (start, end)
                       for n in nodes_of(program)):
                return []
            replacement = suggestion.group(1)
            title = f"Replace field with {replacement}"
    except (Fault, RecursionError):
        return []
    edited = source[:start] + replacement + source[end:]
    checked = server.analyse_overlay(path, {**server.documents, path: edited})
    if checked is None or any(checked.grouped.values()):
        return []
    # A changed import could make a formerly unique match ambiguous.
    if any(checked.sources.get(file) != text for file, text in analysis.sources.items() if file != path):
        return []
    edit = {"range": server._range(lines, start, end), "newText": replacement}
    return [{"title": title, "kind": "quickfix", "diagnostics": [current],
             "edit": {"changes": {uri: [edit]}}}]
