"""Generate stubs only from the checker's missing-method declaration sites."""

import re

from crank_lang.frontend.frontend import Fault, Parser
from crank_lang.integer_types import LANGUAGE_INTEGERS


def _stub(parser, token, newline):
    if token.text != "fn" or parser.t.start != token.start:
        return None
    parser.in_trait = True
    method = parser.decl()
    if method.kind != "fn" or method.attrs.get("trait_default"):
        return None
    # Keep the declared receiver, modes, qualified names and constraints.
    signature = parser.source[token.start:parser.tokens[parser.pos - 1].end]
    signature = signature.replace("\r\n", "\n").replace("\n", newline)
    result = method.attrs["return"]
    if result.name == "error":
        result = result.elem
    if result.name == "void":
        return signature + " { assert(false) }"
    if result.name == "bool":
        value = "false"
    elif result.name in LANGUAGE_INTEGERS:
        value = "0"
    elif result.name in {"f32", "f64"}:
        value = "0.0"
    else:
        return None
    return (signature + " {" + newline + "        assert(false)" + newline +
            "        return " + value + newline + "    }")


def _insertion(analysis, path, diagnostic):
    source = analysis.sources[path]
    start = diagnostic.token.start
    parser = Parser(source)
    parser.pos = next((i for i, t in enumerate(parser.tokens) if t.start == start), -1)
    if parser.t.text != "impl":
        return None
    impl = parser.decl()
    close = parser.tokens[parser.pos - 1]
    if impl.attrs.get("from_fields") or close.text != "}":
        return None
    newline = "\r\n" if "\r\n" in source else "\n"
    indent = re.match(r"[ \t]*", source[source.rfind("\n", 0, start) + 1:start]).group()
    lines = []
    # Notes are in declaration order. Parse the source once for all methods.
    owner = diagnostic.notes[0][1].file
    if owner not in analysis.sources:
        return None
    trait = Parser(analysis.sources[owner])
    for _, token in diagnostic.notes:
        while trait.t.start < token.start and trait.t.kind != "eof":
            trait.take()
        stub = _stub(trait, token, newline)
        if token.file != owner or not stub:
            return None
        lines.append(indent + "    " + stub + newline)
    line = source.rfind("\n", 0, close.start) + 1
    if not source[line:close.start].strip():
        return line, "".join(lines)
    return close.start, newline + "".join(lines) + indent


def trait_actions(server, params):
    from .lsp_server import path_from_uri

    requested = [d for d in (params.get("context") or {}).get("diagnostics", ())
                 if d.get("source") == "crank" and d.get("code") == "E222"]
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
        if diagnostic.code != "E222" or not diagnostic.notes:
            continue
        current = server._diagnostic(lines, diagnostic)
        if not any(d.get("range") == current["range"] and d.get("message") == current["message"]
                   for d in requested):
            continue
        try:
            insertion = _insertion(analysis, path, diagnostic)
        except (Fault, RecursionError):
            continue
        if not insertion:
            continue
        offset, text = insertion
        edited = source[:offset] + text + source[offset:]
        checked = server.analyse_overlay(path, {**server.documents, path: edited})
        if checked is None or any(checked.grouped.values()):
            continue
        edit = {"range": server._range(lines, offset, offset), "newText": text}
        return [{"title": "Add missing trait methods with assert(false) placeholders", "kind": "quickfix",
                 "diagnostics": [current], "edit": {"changes": {uri: [edit]}}}]
    return []
