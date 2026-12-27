"""One module check can supply a closed importer's reference index."""
from contextlib import contextmanager
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_index import IndexStore, ReferenceStore
from crank_lang.tooling.lsp_server import Server
from crank_lang.tooling.lsp_store import Superseded


class ReferenceCaptureTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.library = self.root / "library.crk"
        self.checks = self.root / "checks.crk"
        self.source = ("pub fn wrap(comptime T: Type, value: T) -> T { return value }\n"
                       "pub fn answer() -> i32 { return 7 }\n")
        self.library.write_text(self.source)
        self.checks.write_text("import library.{wrap, answer}\n"
                               "fn use_number() -> i32 { return wrap(i32, answer()) }\n"
                               "fn use_flag() -> bool { return wrap(bool, true) }\n")
        self.document = {"uri": self.library.as_uri()}
        self.server = self.open(self.source)
        self.assertEqual(len(self.references(self.server, 0)), 4)
        self.move(1)

    def open(self, text, stores=1):
        server = Server(io.BytesIO(), stores=stores)
        server.handle({"method": "initialize", "params": {"rootUri": self.root.as_uri()}})
        server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {**self.document, "text": text}}})
        return server

    def move(self, lines):
        text = "\n" * lines + self.source
        self.server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": self.document, "contentChanges": [{"text": text}]}})
        self.fresh = self.open(text, stores=0)

    def references(self, server, line):
        return server.handle({"method": "textDocument/references", "params": {
            "textDocument": self.document, "position": {"line": line, "character": 9}}})

    @contextmanager
    def observe_rechecks(self):
        rechecked = []
        original = IndexStore._recheck

        def observe(index, store, path, *args):
            if isinstance(store, ReferenceStore):
                rechecked.append(path)
            return original(index, store, path, *args)

        with patch.object(IndexStore, "_recheck", observe):
            yield rechecked

    def test_generic_and_ordinary_calls_without_a_second_check(self):
        with self.observe_rechecks() as rechecked:
            for line, count in ((1, 4), (2, 3), (1, 4)):
                expected = self.references(self.fresh, line)
                self.assertEqual(len(expected), count)
                self.assertEqual(self.references(self.server, line), expected)
                store = self.server.reference_stores.held[str(self.checks)][0]
                self.assertFalse(store.captured)
                self.assertIn(str(self.checks), store.index.sound)
        self.assertEqual(rechecked, [])

    def test_capture_failure_uses_whole_index_and_next_edit_recovers(self):
        with patch("crank_lang.tooling.lsp_index.clone_ast", side_effect=RecursionError) as capture:
            self.assertEqual(self.references(self.server, 1), self.references(self.fresh, 1))
            capture.assert_called_once()
        self.assertFalse(self.server.reference_stores.held)
        self.assertIn(str(self.checks), self.server.scanned)
        self.move(2)
        self.assertEqual(self.references(self.server, 2), self.references(self.fresh, 2))
        self.assertIn(str(self.checks), self.server.reference_stores.held)

    def test_interrupted_capture_drops_the_partial_store(self):
        self.server.superseded = lambda: True
        with self.assertRaises(Superseded):
            self.server._importer_references(str(self.checks))
        self.assertFalse(self.server.reference_stores.held)
        self.server.superseded = None
        self.assertEqual(self.references(self.server, 1), self.references(self.fresh, 1))

    def test_program_wide_error_text_declarations_use_separate_index_pass(self):
        self.source += 'pub error Error { Empty = "nothing here" }\n'
        self.checks.write_text(self.checks.read_text().replace("wrap, answer", "wrap, answer, Error")
                               + "fn message() { print(error_message(Error.Empty)) }\n")
        self.move(1)
        with self.observe_rechecks() as rechecked:
            self.assertEqual(self.references(self.server, 1), self.references(self.fresh, 1))
        self.assertIn(self.library, rechecked)
