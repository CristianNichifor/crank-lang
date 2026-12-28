"""Navigation after typing can use only the current open entry's checked spans."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_index import IndexStore, ModuleAnalysis
from crank_lang.tooling.lsp_server import Server


class OpenCaptureTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.library = root / "library.crk"
        self.library.write_text("pub fn wrap(comptime T: Type, value: T) -> T { return value }\n"
                                "pub fn left() -> i32 { return 1 }\n"
                                "pub fn next() -> i32 { return 2 }\n")
        self.entry = root / "main.crk"
        self.source = ("import library.{wrap, left, next}\n"
                       "fn main() { print(wrap(i32, left())) }\n")
        self.entry.write_text(self.source)
        self.document = {"uri": self.entry.as_uri()}
        self.warm, self.whole = Server(io.BytesIO()), Server(io.BytesIO(), stores=0)
        self.send("didOpen", self.source)

    def send(self, method, source=None):
        params = {"textDocument": self.document}
        if method == "didOpen":
            params["textDocument"] = {**self.document, "text": source}
        elif method == "didChange":
            params["contentChanges"] = [{"text": source}]
        for server in (self.whole, self.warm):
            server.handle({"method": "textDocument/" + method, "params": params})
        self.assertEqual(self.warm.published, self.whole.published)

    def store(self):
        return self.warm.stores.held[str(self.entry)][0]

    def compare(self, name, line):
        text = self.warm.documents[str(self.entry)]
        before = text[:text.rindex(name + "(")]
        params = {"textDocument": self.document, "position": {
            "line": before.count("\n"), "character": len(before.split("\n")[-1])}}
        expected = self.whole.definition(params)
        self.assertEqual(expected[0]["uri"], self.library.as_uri())
        self.assertEqual(expected[0]["range"]["start"]["line"], line)
        self.assertEqual(self.warm.definition(params), expected)
        return params

    def test_first_definition_consumes_generic_and_ordinary_spans_without_rechecking(self):
        with patch.object(IndexStore, "_recheck", side_effect=AssertionError) as recheck:
            self.send("didChange", "\n" + self.source)
            self.compare("wrap", 0)
            params = self.compare("left", 1)
            recheck.assert_not_called()
        self.assertIsInstance(self.warm.analysis(str(self.entry)), ModuleAnalysis)
        self.assertFalse(self.store().captured)
        # Hover requests effect documentation and may still need a whole check.
        request = {"method": "textDocument/hover", "params": params}
        self.assertEqual(self.warm.handle(request), self.whole.handle(request))

    def test_second_edit_before_query_changes_target_at_same_offset(self):
        self.send("didChange", "\n" + self.source)
        self.assertTrue(self.store().captured)
        self.send("didChange", "\n" + self.source.replace("left()", "next()"))
        self.compare("next", 2)
        self.assertFalse(self.store().captured)

    def test_dependency_moves_before_first_query(self):
        self.send("didChange", "\n" + self.source)
        self.assertTrue(self.store().captured)
        self.library.write_text("// moved\n" + self.library.read_text())
        self.send("didChange", "\n\n" + self.source)
        self.compare("left", 2)
        self.compare("wrap", 1)
        self.assertFalse(self.store().captured)

    def test_fault_before_query_releases_spans_and_repair_recovers(self):
        self.send("didChange", "\n" + self.source)
        self.assertTrue(self.store().captured)
        self.send("didChange", self.source.replace("left()", "unknown()"))
        self.assertFalse(self.store().captured)
        self.assertTrue(self.warm.published[str(self.entry)][str(self.entry)])
        self.send("didChange", self.source.replace("left()", "next()"))
        self.compare("next", 2)

    def test_first_edit_fails_after_checking_dependency(self):
        self.send("didChange", self.source.replace("left()", "unknown()"))
        self.assertTrue(self.warm.published[str(self.entry)][str(self.entry)])
        self.assertIn(self.library, self.store().modules)
        self.assertFalse(self.store().captured)

    def test_index_failure_releases_unused_spans_before_fallback(self):
        self.send("didChange", "\n" + self.source)
        self.assertTrue(self.store().captured)
        with patch.object(IndexStore, "index", side_effect=RecursionError) as index:
            self.compare("left", 1)
            index.assert_called_once()
        self.assertFalse(self.store().captured)

    def test_save_discards_unqueried_spans_and_uses_whole_analysis(self):
        self.send("didChange", "\n" + self.source)
        self.assertTrue(self.store().captured)
        self.entry.write_text("\n" + self.source)
        self.send("didSave")
        self.assertFalse(self.store().captured)
        self.compare("left", 1)
        self.assertNotIsInstance(self.warm.analysis(str(self.entry)), ModuleAnalysis)
