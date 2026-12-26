"""Generate the missing arms of a match from the checker's exhaustiveness result."""

import re

from crank_lang.frontend.frontend import lex


# A missing variant, and a match on text without its wildcard arm.
CODES = {"E192", "E702"}


def _insertion(source, start, facts):
    from .lsp_server import _brace_pairs

    anchor, owner, variants = facts
    if anchor is None:
        # Without a first arm, only handle a plain name and an empty body.
        empty = re.match(r"match\s+(?:(?:move|borrow)\s+)?\w+\s*\{\s*(?=\})", source[start:])
        if not empty:
            return None
        close = start + empty.end()
    else:
        # The innermost brace pair enclosing the first variant is this match.
        pair = next(((a, b) for a, b in _brace_pairs(source) if start < a < anchor < b), None)
        if pair is None:
            return None
        opening, close = pair
        if variants is None: return _add(source, start, close, lambda indent, newline: f"{indent}    _ {{ assert(false) }}{newline}")
        # Reuse the visible qualifier, even for an aliased namespace. Omit
        # generic arguments only if they can be inferred by the checker.
        tokens, _ = lex(source[opening + 1:anchor])
        prefix = [t for t in tokens if t.kind not in ("space", "nl", "comment", "eof")]
        if not prefix or prefix[0].kind != "id" or prefix[-1].text != ".":
            return None
        owner = prefix[0].text
        if len(prefix) >= 4 and prefix[1].text == "." and prefix[2].kind == "id":
            owner += "." + prefix[2].text

    names = set(re.findall(r"\w+", source))
    binding = "payload"
    suffix = 0
    while binding in names:
        suffix += 1
        binding = f"payload{suffix}"
    return _add(source, start, close, lambda indent, newline: "".join(
        f"{indent}    {owner}.{name}{'(' + binding + ')' if payload else ''} "
        f"{{ assert(false) }}{newline}" for name, payload in variants))


def _add(source, start, close, arms):
    """Where to insert the arms before the closing brace of the match at start, and their text."""
    indent = re.match(r"[ \t]*", source[source.rfind("\n", 0, start) + 1:start]).group()
    newline = "\r\n" if "\r\n" in source else "\n"
    body = arms(indent, newline)
    line = source.rfind("\n", 0, close) + 1
    if not source[line:close].strip():
        return line, body
    return close, newline + body + indent


def match_actions(server, params):
    from .lsp_server import path_from_uri

    requested = [d for d in (params.get("context") or {}).get("diagnostics", ())
                 if d.get("source") == "crank" and d.get("code") in CODES]
    if not requested:
        return []
    uri = params["textDocument"]["uri"]
    path = path_from_uri(uri)
    analysis = server.analysis(path)
    source = analysis.sources.get(path)
    if source is None or server.documents.get(path, source) != source:
        return []
    lines = server.lines_of(analysis, path)
    for diagnostic in analysis.grouped.get(path, ()):
        if diagnostic.code not in CODES:
            continue
        current = server._diagnostic(lines, diagnostic)
        if not any(d.get("range") == current["range"] and d.get("message") == current["message"]
                   for d in requested):
            continue
        start = diagnostic.token.start
        facts = analysis.index.incomplete_matches.get((path, start))
        insertion = facts and _insertion(source, start, facts)
        if not insertion:
            continue
        offset, text = insertion
        edited = source[:offset] + text + source[offset:]
        checked = server.analyse_overlay(path, {**server.documents, path: edited})
        # The user must decide what to return or how to consume a linear payload.
        if checked is None or any(checked.grouped.values()):
            continue
        edit = {"range": server._range(lines, offset, offset), "newText": text}
        return [{"title": "Add missing match arms with assert(false) placeholders", "kind": "quickfix",
                 "diagnostics": [current], "edit": {"changes": {uri: [edit]}}}]
    return []
