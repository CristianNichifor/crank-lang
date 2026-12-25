"""Compare an index from the parts of modules with that of the ordinary analysis of the same state."""
from bisect import bisect_right

from crank_lang.tooling.lsp_index import ModuleAnalysis
from crank_lang.tooling.lsp_server import _NUMBERED, _outline, signature, short_name


def plain(item):
    """An occurrence without the numbers that follow from the whole program: the server never answers with those from parts."""
    return item[0], item[1], _NUMBERED.sub("#", item[2]), item[3]


def declared(analysis):
    return [(node.kind, short_name(node.attrs.get("display_name", node.value)), signature(node) if node.kind == "fn" else _outline(node),
             bool(node.attrs.get("variant_record")), analysis.index.site(node.token, node.value), node.token.start)
            for node in analysis.declarations() if node.kind in {"fn", "type", "enum", "context", "foreign_allocator", "trait"} and node.value]


def differences(parts, whole):
    """What the two say differently, as text; an empty list if nothing."""
    found = []
    def same(what, one, other):
        if one != other: found.append(f"{what}: {str(one)[:700]} != {str(other)[:700]}")
    same("loaded", parts.loaded, whole.loaded)
    same("sources", parts.sources, whole.sources)
    if found or not whole.loaded or not isinstance(parts, ModuleAnalysis): return found
    for file in parts.sources:
        items, mixed = ([*map(plain, held)] for held in parts.index._of(file))
        expected, copies = [*map(plain, whole.index.occurrences.get(file, []))], set(mixed)
        same(f"names in {file}", sorted({*items, *mixed} - {*expected}, key=str), sorted({*expected} - {*items, *mixed}, key=str))
        # Of the occurrences at one place the first one counts, and of the bindings of one name in a function.
        one, other = ([item for item in dict.fromkeys(held) if item not in copies] for held in (items, expected))
        same(f"first in {file}", sorted(one, key=lambda item: item[:2]), sorted(other, key=lambda item: item[:2]))
        starts, members = parts.index._declarations[file].starts, whole.index.field_sites | whole.index.variant_sites
        one, other = (sorted((item for item in held if item[3] == (file, *item[:2]) and item[3] not in members), key=lambda item: bisect_right(starts, item[0]))
                      for held in (one, other))
        same(f"bindings in {file}", one, other)
    for name in ("field_sites", "variant_sites"): same(name, getattr(parts.index, name) ^ getattr(whole.index, name), set())
    same("documented", parts.index.documented ^ whole.index.functions.keys(), set())
    closures = {(where, text) for part in parts.index._parts for where, text in part.closures.items()}
    same("closures", {*whole.index.closures.items()} - closures, set())
    same("closure places", {where for where, _ in closures} ^ whole.index.closures.keys(), set())
    # The compiler adds functions of its own (__name). They stand elsewhere in the order, and without a place nobody finds them.
    one, other = ([(item[0], *(_NUMBERED.sub("#", text) for text in item[1:3]), *item[3:]) for item in declared(held)] for held in (parts, whole))
    same("order of declarations", *([item for item in held if not item[1].startswith("__")] for held in (one, other)))
    same("added declarations", *({item for item in held if item[1].startswith("__") and item[4]} for held in (one, other)))
    return found
