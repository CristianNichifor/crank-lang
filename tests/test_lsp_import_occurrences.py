"""References to one file skip the documents that can only name it in an import list, with the answers of the whole join."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]

from crank_lang.tooling.lsp_index import GENERIC, ModuleIndex  # noqa: E402
from crank_lang.tooling.lsp_server import Server  # noqa: E402

TARGET = ("/deep", 0, 4)
SOURCES = {"/deep": "pub fn held() { }\n", "/user": "import deep\nfn a() { deep.held() }\n",
           "/lister": "import deep.{held}\nfn own() { }\n", "/plain": "fn alone() { }\n"}
LISTED = {"/lister": [(13, 17, "fn held()", TARGET)]}


class _Declared:
    """Declarations of one file, counting how often the declaration index is asked for."""

    def __init__(self, file, text, items=()):
        self.file, self.text, self.starts, self.asked = file, text, [], 0
        self.has_import_list = ".{" in text
        self._items = {file: list(items)} if items else {}

    def index(self, form):
        self.asked += 1
        return SimpleNamespace(occurrences=self._items)


def _import_lists(file, lookup, index, selected=None):
    for item in LISTED.get(file, ()):
        index.occurrences.setdefault(file, []).append(item)


def _made(sources=SOURCES):
    declared = [_Declared("/deep", SOURCES["/deep"], [(7, 11, "fn held()", ("/deep", 7, 11))]),
                _Declared("/user", SOURCES["/user"]),
                _Declared("/lister", SOURCES["/lister"], [(22, 25, "fn own()", ("/lister", 22, 25))]),
                _Declared("/plain", SOURCES["/plain"], [(3, 8, "fn alone()", ("/plain", 3, 8))])]
    parts = [SimpleNamespace(files={"/deep": [(7, 11, "fn held()", ("/deep", 7, 11))]}, included=[{}, {}, {}], reads={"/deep": {"/deep"}}),
             SimpleNamespace(files={"/user": [(26, 30, "fn held()", TARGET)]}, included=[{}, {}, {}], reads={"/deep": {"/user"}}),
             SimpleNamespace(files={"/lister": [(22, 25, "fn own()", ("/lister", 22, 25))]}, included=[{}, {}, {}], reads={"/lister": {"/lister"}}),
             SimpleNamespace(files={"/plain": [(3, 8, "fn alone()", ("/plain", 3, 8))]}, included=[{}, {}, {}], reads={"/plain": {"/plain"}})]
    index = ModuleIndex(SimpleNamespace(sources=dict(sources)), {}, parts, declared, GENERIC)
    return index, {held.file: held for held in declared}


def _sites(pairs):
    return [(file, start, end) for file, items in pairs for start, end, _, site in items if site == TARGET]


class ImportListReferences(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(Server, "_index_import_lists", staticmethod(_import_lists))
        patcher.start()
        self.addCleanup(patcher.stop)

    def fresh(self, sources=SOURCES):
        """What every file of a new index says, in the order of the sources."""
        index, _ = _made(sources)
        pairs = []
        for file in index.sources:
            items, mixed = index._of(file)
            pairs.append((file, [*items, *mixed]))
        return _sites(pairs)

    def test_same_sites_in_the_same_order_without_indexing_the_listing_document(self):
        index, declared = _made()
        found = _sites(index.uses("/deep"))
        self.assertEqual(found, self.fresh())
        self.assertEqual(found, [("/user", 26, 30), ("/lister", 13, 17)])
        self.assertEqual(declared["/lister"].asked, 0)
        self.assertNotIn("/lister", index._files)
        self.assertNotIn("/lister", index._joined)
        self.assertEqual(declared["/plain"].asked, 0)
        self.assertEqual(declared["/user"].asked, 1)

    def test_a_later_whole_answer_for_the_document_is_complete_and_reuses_the_import_lists(self):
        index, declared = _made()
        list(index.uses("/deep"))
        with patch.object(Server, "_index_import_lists", side_effect=AssertionError("resolved twice")):
            items = index.listed("/lister")
        self.assertEqual(items, [(22, 25, "fn own()", ("/lister", 22, 25)), (22, 25, "fn own()", ("/lister", 22, 25)), *LISTED["/lister"]])
        self.assertEqual(declared["/lister"].asked, 1)
        # Once the whole document is known, references use it as before.
        self.assertEqual(dict(index.uses("/deep"))["/lister"], items)

    def test_every_file_is_still_whole_without_a_declaring_file(self):
        index, declared = _made()
        whole = dict(index.uses())
        self.assertEqual(list(whole), list(SOURCES))
        self.assertEqual(whole["/lister"][-1], LISTED["/lister"][0])
        self.assertEqual(declared["/lister"].asked, 1)

    def test_a_document_whose_text_is_not_the_checked_one_is_joined_whole(self):
        stale = {**SOURCES, "/lister": SOURCES["/lister"] + "// edited\n"}
        index, declared = _made(stale)
        found = _sites(index.uses("/deep"))
        self.assertEqual(found, self.fresh(stale))
        self.assertIn("/lister", index._files)
        self.assertEqual(declared["/lister"].asked, 1)

    def test_an_unchecked_document_is_joined_whole(self):
        index, _ = _made({**SOURCES, "/extra": "import deep.{held}\n"})
        with patch.dict(LISTED, {"/extra": [(13, 17, "fn held()", TARGET)]}):
            found = _sites(index.uses("/deep"))
        self.assertEqual(found, [("/user", 26, 30), ("/lister", 13, 17), ("/extra", 13, 17)])
        self.assertIn("/extra", index._files)


if __name__ == "__main__":
    unittest.main()
