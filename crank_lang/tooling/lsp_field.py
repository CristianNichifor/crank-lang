"""Offer a checked correction for a uniquely suggested, visible record field."""
from pathlib import Path

from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import Fault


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


def field_actions(server, params):
    from .lsp_server import _SUGGESTION, path_from_uri

    requested = [d for d in (params.get("context") or {}).get("diagnostics", ())
                 if d.get("source") == "crank" and d.get("code") == "E107"]
    if not requested:
        return []
    uri = params["textDocument"]["uri"]
    path = path_from_uri(uri)
    source = server.documents.get(path)
    if not source:
        return []
    analysis = server.analysis(path)
    found = analysis.grouped.get(path, ())
    if analysis.sources.get(path) != source or len(found) != 1 or found[0].code != "E107":
        return []
    issue = found[0]
    # missing_field emits this form only for one close visible spelling.
    # Field names are literal, even if they look like module-renamed symbols.
    suggestion = _SUGGESTION.fullmatch(issue.hint or "")
    if not suggestion:
        return []
    lines = server.lines_of(analysis, path)
    current = server._diagnostic(lines, issue, analysis)
    if not any(d.get("range") == current["range"] and d.get("message") == current["message"] for d in requested):
        return []
    token = issue.token
    replacement = suggestion.group(1)
    if not _one_typo(token.text, replacement):
        return []
    selection = params.get("range")
    if selection is not None:
        start, end = (lines.offset(selection[key], server.encoding) for key in ("start", "end"))
        if not token.start <= start <= end <= token.end or server._range(lines, start, end) != selection:
            return []
    try:
        program = server.parse_cache.parse(Path(path), source)
    except (Fault, RecursionError):
        return []
    if not any(n.kind == "member" and n.value == token.text and (n.token.start, n.token.end) == (token.start, token.end)
               for n in nodes_of(program)):
        return []
    edited = source[:token.start] + replacement + source[token.end:]
    checked = server.analyse_overlay(path, {**server.documents, path: edited})
    if checked is None or any(checked.grouped.values()):
        return []
    # A changed import could make a formerly unique match ambiguous.
    if any(checked.sources.get(file) != text for file, text in analysis.sources.items() if file != path):
        return []
    edit = {"range": current["range"], "newText": replacement}
    return [{"title": f"Replace field with {replacement}", "kind": "quickfix", "diagnostics": [current],
             "edit": {"changes": {uri: [edit]}}}]
