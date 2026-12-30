"""Remove an explicit buffer.reserve element type only after checking the inferred call."""

from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import Fault, lex


def _candidate(source, start, end):
    tokens, issues = lex(source)
    if issues:
        return
    code = [token for token in tokens if token.kind not in ("space", "nl", "comment")]
    for i, token in enumerate(code):
        if token.start > start:
            break
        if token.text != "buffer" or [t.text for t in code[i + 1:i + 4]] != [".", "reserve", "("]:
            continue
        opening = code[i + 3]
        depth, commas = 1, []
        for j in range(i + 4, len(code)):
            current = code[j]
            if current.text == "(":
                depth += 1
            elif current.text == ")":
                depth -= 1
                if not depth:
                    if end <= current.end and len(commas) == 2 and code[commas[0] + 1].text == "mut":
                        # Only spaces immediately after the separator belong to
                        # the edit. Keep newlines and comments before mut.
                        finish = code[commas[0]].end
                        while finish < code[commas[0] + 1].start and source[finish] in " \t":
                            finish += 1
                        if "//" not in source[opening.end:finish]:
                            yield opening.start, opening.end, finish
                    break
            elif depth == 1 and current.text == ",":
                commas.append(j)


def _shape(value):
    """Keep the lowered operands, bindings, types and allocation metadata."""
    if isinstance(value, dict):
        return {key: _shape(item) for key, item in value.items()
                if key not in {"line", "column", "start", "end"}}
    if isinstance(value, list):
        return [_shape(item) for item in value]
    return value


def _evidence(analysis, path, offset):
    ir = analysis._lowered()
    if ir is None:
        return None
    calls = [(fn, node) for fn in ir.functions.values() if fn.token.file == path
             for node in nodes_of(fn) if node.kind == "call" and node.token.file == path
             and node.token.start == offset]
    if len(calls) != 1:
        return None
    fn, call = calls[0]
    # One observed specialization cannot justify rewriting a generic body.
    if fn.attrs.get("specialization_identity") or call.attrs.get("callee") != "allocator_reserve":
        return None
    return fn.value, call.attrs["resolved"], _shape(call.dump())


def reserve_actions(server, params):
    from .lsp_server import LineIndex, path_from_uri

    selection = params.get("range")
    uri = params["textDocument"]["uri"]
    path = path_from_uri(uri)
    source = server.documents.get(path)
    if not selection or not source or "reserve" not in source:
        return []
    lines = LineIndex(source)
    start, end = (lines.offset(selection[key], server.encoding) for key in ("start", "end"))
    if start > end or server._range(lines, start, end) != selection:
        return []
    if "reserve" not in lines.line_text(selection["start"]["line"]):
        return []
    try:
        candidates = list(_candidate(source, start, end))
        if len(candidates) != 1:
            return []
        offset, begin, finish = candidates[0]
        original = server.analysis(path)
        if original.sources.get(path) != source or any(original.grouped.values()) or original.program is None:
            return []
        before = _evidence(original, path, offset)
        if before is None:
            return []
        edited = source[:begin] + source[finish:]
        checked = server.analyse_overlay(path, {**server.documents, path: edited})
        if (checked is None or any(checked.grouped.values())
                or checked.sources != {**original.sources, path: edited}
                or before != _evidence(checked, path, offset)):
            return []
    except (Fault, RecursionError):
        return []
    edit = {"range": server._range(lines, begin, finish), "newText": ""}
    return [{"title": "Omit inferred buffer.reserve element type", "kind": "refactor.rewrite",
             "edit": {"changes": {uri: [edit]}}}]
