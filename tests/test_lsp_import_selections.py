"""A cold open resolves each selected declaration once, however many files import it."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling import lsp_server
from crank_lang.tooling.lsp_server import Server, SymbolIndex
from crank_lang.tooling.lsp_store import Superseded


class SelectedImportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.main, self.first, self.second, self.helper, self.other = (
            root / f"{name}.crk" for name in ("main", "first", "second", "helper", "other"))
        self.helper.write_text("pub fn number() -> i32 { return 7 }\n")
        self.other.write_text("pub fn number() -> i64 { return 9 }\n")
        self.first.write_text("import helper.{number}\npub fn one() -> i32 { return number() }\n")
        self.second.write_text("import other.{number}\npub fn two() -> i64 { return number() }\n")
        self.source = ("import first.{one}\nimport second.{two}\nimport helper.{number}\n"
                       "fn main() { print(one())\n print(two())\n print(number()) }\n")
        self.server = Server(io.BytesIO())
        self.server.documents[str(self.main)] = self.source

    def analyse(self):
        analysis = self.server.analyse(str(self.main), opening=True)
        self.assertFalse(any(analysis.grouped.values()))
        self.assertTrue(analysis.loaded)
        return analysis

    def test_shared_declaration_is_resolved_once_with_the_same_answers(self):
        analysis = self.analyse()
        lookup = Server._importable(analysis.program.children, SymbolIndex(analysis.sources))
        separate = SymbolIndex(analysis.sources)
        for file in separate.sources:  # no sharing between files
            Server._index_import_lists(file, lambda _: lookup, separate)
        shared = SymbolIndex(analysis.sources)
        with patch.object(lsp_server, "signature", wraps=lsp_server.signature) as signature:
            Server._index_imports(analysis.program, shared)
        # one, two, helper.number and other.number, for five selected names.
        self.assertEqual(signature.call_count, 4)
        self.assertEqual(sum(map(len, shared.occurrences.values())), 5)
        self.assertEqual(shared.occurrences, separate.occurrences)

    def test_equal_names_from_different_modules_stay_apart(self):
        index = self.analyse().index
        for importer, text, target in ((self.main, self.source, self.helper),
                                       (self.first, self.first.read_text(), self.helper),
                                       (self.second, self.second.read_text(), self.other)):
            self.assertEqual(index.at(str(importer), text.index("number"))[3][0], str(target))

    def test_a_later_analysis_sees_the_changed_declaration(self):
        offset = self.source.index("one")
        before = self.analyse().index.at(str(self.main), offset)
        self.assertEqual(before[2], "fn one() -> i32")
        self.first.write_text("// moved\npub fn one() -> i64 { return 3 }\n")
        after = self.analyse().index.at(str(self.main), offset)
        self.assertEqual(after[2], "fn one() -> i64")
        self.assertEqual(after[3][:2], (str(self.first), self.first.read_text().index("one")))

    def test_a_shared_name_still_notices_a_superseded_analysis(self):
        analysis = self.analyse()
        lookup = Server._importable(analysis.program.children, SymbolIndex(analysis.sources))
        index, selected = SymbolIndex(analysis.sources), {}
        Server._index_import_lists(str(self.first), lambda _: lookup, index, selected)
        self.assertEqual(len(selected), 1)
        index.stop = lambda: True
        with self.assertRaises(Superseded):
            Server._index_import_lists(str(self.first), lambda _: lookup, index, selected)


if __name__ == "__main__":
    unittest.main()
