"""Module navigation shares work only within the current analysis."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from crank_lang.tooling import lsp_server
from crank_lang.tooling.lsp_index import GENERIC, ModuleIndex, NeedsWhole, Part


class CountedParts(list):
    visits = 0

    def __iter__(self):
        for part in super().__iter__():
            self.visits += 1
            yield part


def make_index(sources, parts, joined=None):
    return ModuleIndex(SimpleNamespace(sources=sources), {} if joined is None else joined,
                       parts, [], GENERIC)


def part(files, variants=None):
    return Part(files, {}, {}, [{}, variants or {}, {}], {})


class ModuleContributors(unittest.TestCase):
    def test_many_files_keep_the_order_of_independent_joins_with_linear_part_visits(self):
        parts = CountedParts()
        sources = {f"/m{i}.crk": "item\n" for i in range(40)}
        target = ("/m0.crk", 0, 4)
        for file in reversed(sources):
            parts.append(part({file: [(0, 4, "item", target)]}))
        # An included variant can be the only contribution or accompany
        # an ordinary occurrence. Both must appear exactly once.
        file = "/m20.crk"
        first, second = (5, 6, "first", (file, 5, 6)), (8, 9, "second", (file, 8, 9))
        sources[file] += "a, b\n"
        parts[0].included[GENERIC][file] = [first]
        next(part for part in parts if file in part.files).included[GENERIC][file] = [second]
        sources["/empty.crk"] = ""
        expected = {path: make_index(sources, parts).listed(path) for path in sources}
        parts.visits = 0
        index = make_index(sources, parts)
        self.assertEqual(index.at("/m0.crk", 4), (0, 4, "item", target))
        self.assertEqual(index.listed("/m1.crk"), expected["/m1.crk"])
        self.assertIsNone(index._contributors)
        self.assertEqual(dict(index.uses()), {path: items for path, items in expected.items() if items})
        self.assertEqual(index.listed(file), [(0, 4, "item", target), first, second])
        self.assertEqual(index.at(file, 8), second)
        self.assertLessEqual(parts.visits, 5 * len(parts))
        self.assertFalse(index._contributors)

    def test_generic_disagreement_and_subsequent_relocation(self):
        name = "/shared.crk"
        sources = {"/a": "", "/b": "", name: "key\n"}
        a, b = (0, 3, "key: u8", None), (0, 3, "key: i32", None)
        joined = {}
        index = make_index(sources, [part({name: [a]}), part({name: [b]})], joined)
        self.assertEqual(list(index.uses()), [(name, [a, b])])
        with self.assertRaises(NeedsWhole):
            index.at(name, 2)
        moved = (1, 4, "key: u8", None)
        newer = make_index({**sources, name: "\nkey\n"}, [part({name: [moved]})], joined)
        self.assertEqual(list(newer.uses()), [(name, [moved])])
        self.assertIsNone(newer.at(name, 0))
        self.assertEqual(newer.at(name, 4), moved)

    def test_shared_import_selection_preserves_offsets_and_rechecks_after_edit(self):
        target = "/w/lib.crk"
        importers = {f"/w/f{i}.crk": "\n" * i + "import lib.{Row}\n" for i in range(12)}
        for prefix in ("", "// changed\n"):
            sources = {target: prefix + "pub type Row { }\n", **importers}
            index = make_index(sources, [])
            start = sources[target].index("Row")
            node = SimpleNamespace(kind="type", attrs={}, value="Row", children=[],
                                   token=SimpleNamespace(file=target, start=start))
            hover = lsp_server._outline(node)
            with (patch.object(index, "nodes", return_value=[node]),
                  patch.object(lsp_server, "_outline", wraps=lsp_server._outline) as outline):
                for file, text in importers.items():
                    at = text.index("Row")
                    self.assertEqual(index.at(file, at), (at, at + 3, hover, (target, start, start + 3)))
                self.assertEqual(outline.call_count, 1)


if __name__ == "__main__":
    unittest.main()
