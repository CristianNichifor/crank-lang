"""A cold diagnostic pass only needs a declaration lookup for selected imports."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Server, SymbolIndex


class ColdImportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.main = root / "main.crk"
        self.worker = root / "worker.crk"
        self.helper = root / "helper.crk"
        self.helper.write_text("pub fn number() -> i32 { return 7 }\n")
        self.server = Server(io.BytesIO())

    def check(self, source, expected):
        path = str(self.main)
        self.server.documents[path] = source
        with patch.object(Server, "_importable", wraps=Server._importable) as lookup:
            analysis = self.server.analyse(path, opening=True)
        self.assertFalse(any(analysis.grouped.values()))
        self.assertTrue(analysis.loaded)
        self.assertEqual(lookup.call_count, expected)
        return analysis.index

    def test_qualified_names_do_not_build_a_declaration_lookup(self):
        index = self.check('import "project:helper"\nfn main() { print(helper.number()) }\n', 0)
        self.assertEqual(index.at(str(self.main), self.server.documents[str(self.main)].index("number"))[3][0],
                         str(self.helper))

    def test_selected_imports_share_one_lookup_across_modules(self):
        self.worker.write_text("import helper.{number}\npub fn value() -> i32 { return number() }\n")
        main = "import worker.{value}\nfn main() { print(value()) }\n"
        index = self.check(main, 1)
        self.assertEqual(index.at(str(self.main), main.index("value"))[3][0], str(self.worker))
        self.assertEqual(index.at(str(self.worker), self.worker.read_text().index("number"))[3][0], str(self.helper))

        # All declaration paths are already canonical in the source map.
        analysis = self.server.analyses[str(self.main)]
        fresh = SymbolIndex(index.sources)
        with patch.object(Path, "resolve", side_effect=AssertionError("resolved source twice")):
            Server._index_imports(analysis.program, fresh)
        self.assertEqual(fresh.at(str(self.main), main.index("value"))[3][0], str(self.worker))
