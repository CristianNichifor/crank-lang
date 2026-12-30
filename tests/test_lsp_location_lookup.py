"""Import lists and the type name under the cursor are found with less walking, at the same places and in the same order."""
import gc
import re
import sys
import unittest
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]

from crank_lang.tooling import lsp_server  # noqa: E402
from crank_lang.tooling.lsp_server import Server, SymbolIndex, _identifier_at  # noqa: E402
from crank_lang.tooling.lsp_store import Superseded  # noqa: E402

DEEP, OTHER, MAIN, PLAIN = "/w/deep.crk", "/w/other.crk", "/w/main.crk", "/w/plain.crk"
SOURCES = {
    DEEP: "pub type Row { }\npub type Key { }\n",
    OTHER: "pub type Row { }\n",
    MAIN: "import deep.{Row, Key}\nimport other.{Row}\nimport deep.{Key, Missing}\n",
    PLAIN: "import deep\n// no list: deep.Row\nfn alone() { }\n",
}


class _Node:
    def __init__(self, file, value, start):
        self.kind, self.value, self.attrs, self.children = "type", value, {}, []
        self.token = SimpleNamespace(file=file, start=start)


def _nodes(sources=SOURCES):
    return [_Node(DEEP, "Row", sources[DEEP].index("Row")), _Node(DEEP, "Key", sources[DEEP].index("Key")),
            _Node(OTHER, "Row", sources[OTHER].index("Row"))]


def _old_identifier_at(source, offset):
    word = next((m for m in re.finditer(r"[A-Za-z_][A-Za-z0-9_]*", source) if m.start() <= offset <= m.end()), None)
    return None if word is None else word.span()


class ImportLists(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(lsp_server, "_outline", lambda node: f"type {node.value}")
        patcher.start()
        self.addCleanup(patcher.stop)

    def listed(self, file, sources=SOURCES, nodes=None, selected=None):
        index, asked = SymbolIndex(dict(sources)), []
        nodes = _nodes(sources) if nodes is None else nodes

        def lookup(sink):
            asked.append(sink)
            return Server._importable(nodes, sink)

        Server._index_import_lists(file, lookup, index, selected)
        return index, asked

    def test_each_name_has_its_exact_span_and_the_site_of_its_own_module_in_source_order(self):
        index, _ = self.listed(MAIN)
        row, key, other = (DEEP, 9, 12), (DEEP, 26, 29), (OTHER, 9, 12)
        self.assertEqual(index.occurrences, {MAIN: [
            (13, 16, "type Row", row), (18, 21, "type Key", key),
            (37, 40, "type Row", other),
            (55, 58, "type Key", key)]})
        text = SOURCES[MAIN]
        self.assertEqual([text[start:end] for start, end, *_ in index.occurrences[MAIN]], ["Row", "Key", "Row", "Key"])
        for file, start, end in (row, key, other):
            self.assertIn(SOURCES[file][start:end], ("Row", "Key"))

    def test_a_file_without_a_list_asks_for_no_declarations(self):
        for text in (SOURCES[PLAIN], "", "fn a() { }\n"):
            index, asked = self.listed(PLAIN, {**SOURCES, PLAIN: text})
            self.assertEqual((index.occurrences, asked), ({}, []))
        # The spelling alone, outside an import, is still no list.
        index, asked = self.listed(PLAIN, {**SOURCES, PLAIN: "// deep.{Row}\nfn a() { }\n"})
        self.assertEqual((index.occurrences, asked), ({}, []))

    def test_the_path_of_a_declaring_file_is_taken_apart_once_for_a_file(self):
        names = [f"N{i}" for i in range(6)]
        text = "import far.{" + ", ".join(names) + "}\n"
        declared = {"/w/near.crk": "".join(f"type {name} {{ }}\n" for name in names),
                    "/w/far.crk": "".join(f"type {name} {{ }}\n" for name in names)}
        sources = {**declared, MAIN: text}
        nodes = [_Node(file, name, body.index(name)) for file, body in declared.items() for name in names]
        made = []

        def counted(path):
            made.append(path)
            return Path(path)

        with patch.object(lsp_server, "Path", counted):
            index, _ = self.listed(MAIN, sources, nodes)
        self.assertEqual(sorted(made), ["/w/far.crk", "/w/near.crk"])
        items = index.occurrences[MAIN]
        self.assertEqual([text[start:end] for start, end, *_ in items], names)
        self.assertEqual([site for *_, site in items],
                         [("/w/far.crk", declared["/w/far.crk"].index(name), declared["/w/far.crk"].index(name) + 2) for name in names])

    def test_an_edit_is_answered_from_the_new_text_alone(self):
        before, _ = self.listed(MAIN)
        edited = {**SOURCES, DEEP: "// moved\n" + SOURCES[DEEP], MAIN: "\n" + SOURCES[MAIN]}
        after, _ = self.listed(MAIN, edited)
        self.assertEqual(after.occurrences[MAIN], [
            (start + 1, end + 1, hover, (file, low + 9, high + 9) if file == DEEP else (file, low, high))
            for start, end, hover, (file, low, high) in before.occurrences[MAIN]])
        # The first answer is untouched, and a module that moved is looked up again.
        self.assertEqual(before.occurrences[MAIN][0], (13, 16, "type Row", (DEEP, 9, 12)))
        moved = [_Node("/w/sub/deep.crk", "Row", 9)]
        index, _ = self.listed(MAIN, {**SOURCES, "/w/sub/deep.crk": SOURCES[DEEP]}, moved)
        self.assertEqual(index.occurrences[MAIN][0], (13, 16, "type Row", ("/w/sub/deep.crk", 9, 12)))

    def test_a_shared_selection_is_reused_and_still_notices_that_it_is_superseded(self):
        selected = {}
        first, _ = self.listed(MAIN, selected=selected)
        self.assertEqual(set(selected), {("/deep", "Row"), ("/deep", "Key"), ("/other", "Row"), ("/deep", "Missing")})
        self.assertIsNone(selected["/deep", "Missing"])
        with patch.object(lsp_server, "Path", side_effect=AssertionError("looked up twice")):
            second, _ = self.listed(MAIN, selected=selected)
        self.assertEqual(second.occurrences, first.occurrences)
        index = SymbolIndex(dict(SOURCES))
        index.stop = lambda: True
        with self.assertRaises(Superseded):
            Server._index_import_lists(MAIN, lambda sink: {}, index, selected)

    def test_nothing_of_a_program_is_held_after_its_index_is_dropped(self):
        nodes = _nodes()
        held = [weakref.ref(node) for node in nodes]
        index, asked = self.listed(MAIN, nodes=nodes)
        kept = weakref.ref(index)
        del nodes, index, asked
        gc.collect()
        self.assertEqual([ref() for ref in (*held, kept)], [None] * 4)
        self.assertIsNone(Server._index_import_lists.__closure__)


class IdentifierUnderTheCursor(unittest.TestCase):
    TEXTS = ("type Row { id: Key, size_2: i32 }\nfn a(x: Row) -> Row9 { }\n", "9lives _x a1b 12 __ é_name näme x", "", "a", "1", " ",
             "x\n\ny", "abc", "12ab34 cd")

    def test_every_offset_gives_the_span_of_the_whole_scan(self):
        for text in self.TEXTS:
            for offset in range(-2, len(text) + 3):
                with self.subTest(text=text, offset=offset):
                    self.assertEqual(_identifier_at(text, offset), _old_identifier_at(text, offset))

    def test_exact_spans(self):
        text = self.TEXTS[0]
        self.assertEqual(_identifier_at(text, 5), (5, 8))
        self.assertEqual(_identifier_at(text, 8), (5, 8))    # just after the name
        self.assertEqual(_identifier_at(text, 9), None)
        self.assertEqual(text[slice(*_identifier_at(text, 22))], "size_2")
        self.assertEqual(_identifier_at("12ab34 cd", 1), None)  # digits before a name are not part of it
        self.assertEqual(_identifier_at("12ab34 cd", 6), (2, 6))


if __name__ == "__main__":
    unittest.main()
