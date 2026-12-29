"""Conservative namespace import fixes for the language server."""

import re
from pathlib import Path

from crank_lang.frontend.frontend import Fault, lex
from crank_lang.frontend.modules import SOURCE_SUFFIX, bundled_spelling, named_collections, parse_import
from crank_lang.frontend.target_files import has_module


def _namespace(diagnostic, tokens):
    # A type error points at the declaration, not necessarily at the type.
    if diagnostic.code == "E294":
        match = re.fullmatch(r"Unknown namespace ([A-Za-z_]\w*)", diagnostic.message)
        return match[1] if match else None
    for i, token in enumerate(tokens):
        if token.start != diagnostic.token.start:
            continue
        if diagnostic.code == "E295":  # An unresolved qualified call points at its member.
            i -= 2
        if (i >= 0 and i + 2 < len(tokens) and tokens[i].kind == "id"
                and tokens[i + 1].text == "." and tokens[i + 2].kind == "id"
                and (i == 0 or tokens[i - 1].text != ".")):
            return tokens[i].text
    return None


def _insertion(source, tokens):
    # Keep module comments and the module declaration first. Never separate
    # an item doc comment from its declaration.
    offset = 0
    for token in tokens:
        if token.kind in ("space", "nl"):
            continue
        if token.text == "module":
            return source.index("\n", token.end) + 1
        if token.kind != "comment" or token.text.startswith("///"):
            break
        offset = source.index("\n", token.end) + 1
    return offset


def _candidates(name, roots, documents):
    bundled = bundled_spelling(name)
    if bundled:
        yield bundled
    for collection, root in roots.items():
        # Match OverlayLoader.source_exists for new plain files. Target
        # variants still follow the compiler's on-disk selection.
        plain = root / (name + SOURCE_SUFFIX)
        if str(plain) in documents or has_module(plain):
            yield f"{collection}:{name}"


def auto_import_actions(server, params):
    """Offer one unambiguous import if it makes the open entry check cleanly."""
    from .lsp_server import path_from_uri

    requested = [item for item in (params.get("context") or {}).get("diagnostics", ())
                 if item.get("source") == "crank" and item.get("code") in ("E101", "E294", "E295")]
    if not requested:
        return []
    uri = params["textDocument"]["uri"]
    path = path_from_uri(uri)
    analysis = server.analysis(path)
    source = analysis.sources.get(path)
    if source is None or server.documents.get(path, source) != source:
        return []
    lines = server.lines_of(analysis, path)
    try:
        roots = named_collections(path)
        program = server.parse_cache.parse(Path(path), source)
        imports = [parse_import(node, lambda: roots) for node in program.children if node.kind == "import"]
        tokens, _ = lex(source)
        offset = _insertion(source, tokens)
    except (Fault, OSError, ValueError):
        return []
    significant = [t for t in tokens if t.kind not in ("space", "comment", "nl")]
    tried = set()
    for diagnostic in analysis.grouped.get(path, ()):
        current = server._diagnostic(lines, diagnostic)
        if not any(all(item.get(key) == current[key] for key in ("code", "range", "message"))
                   for item in requested):
            continue
        name = _namespace(diagnostic, significant)
        if not name or name in tried or any(alias == name for _, _, alias in imports):
            continue
        tried.add(name)
        candidates = list(_candidates(name, roots, server.documents))
        if len(candidates) != 1 or any(module == candidates[0] for module, _, _ in imports):
            continue
        statement = f'import "{candidates[0]}"'
        addition = statement + ("\r\n" if "\r\n" in source else "\n")
        edited = source[:offset] + addition + source[offset:]
        checked = server.analyse_overlay(path, {**server.documents, path: edited})
        if checked is None or any(checked.grouped.values()):
            continue
        edit = {"range": server._range(lines, offset, offset), "newText": addition}
        return [{"title": statement, "kind": "quickfix", "diagnostics": [current],
                 "edit": {"changes": {uri: [edit]}}}]
    return []
