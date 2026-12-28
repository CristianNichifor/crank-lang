"""Checked edits for missing match arms and text operands."""

import re

from crank_lang.frontend.frontend import lex


CODES = {"E192", "E702", "E704"}


def _text_operand(source, diagnostic):
    """Wrap only a plain place for which the checker named a byte conversion."""
    # Do not silently drop a move, change a borrow or rewrite a computed expression.
    start = diagnostic.token.start
    match = re.match(r"match\s+(\w+(?:\.\w+)*)\s*\{", source[start:])
    if not match:
        return None
    place = match.group(1)
    # Use the current compiler hint, never a replacement supplied by the editor.
    # This also distinguishes the bundled Text (possibly aliased) from a namesake.
    hint = re.fullmatch(r"Write match (view|\w+\.as_bytes)\(" + re.escape(place)
                        + r"\) \{ \.\.\. \} to match its bytes\.", diagnostic.hint or "")
    if not hint:
        return None
    call = hint.group(1)
    return start + match.start(1), start + match.end(1), f"{call}({place})", f"Match bytes with {call}"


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
        if not any(d.get("code") == diagnostic.code and d.get("range") == current["range"]
                   and d.get("message") == current["message"]
                   for d in requested):
            continue
        start = diagnostic.token.start
        if diagnostic.code == "E704":
            if path not in server.documents or len(analysis.grouped[path]) != 1:
                continue
            selection = params.get("range")
            if selection is not None:
                a, b = (lines.offset(selection[key], server.encoding) for key in ("start", "end"))
                if not start <= a <= b <= diagnostic.token.end or server._range(lines, a, b) != selection:
                    continue
            change = _text_operand(source, diagnostic)
            if not change:
                continue
            offset, end, text, title = change
        else:
            facts = analysis.index.incomplete_matches.get((path, start))
            insertion = facts and _insertion(source, start, facts)
            if not insertion:
                continue
            offset, text = insertion
            end = offset
            title = "Add missing match arms with assert(false) placeholders"
        edited = source[:offset] + text + source[end:]
        checked = server.analyse_overlay(path, {**server.documents, path: edited})
        # The user must decide what to return or how to consume a linear payload.
        if checked is None or any(checked.grouped.values()):
            continue
        edit = {"range": server._range(lines, offset, end), "newText": text}
        return [{"title": title, "kind": "quickfix",
                 "diagnostics": [current], "edit": {"changes": {uri: [edit]}}}]
    return []
