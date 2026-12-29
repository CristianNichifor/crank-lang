"""The first application entry can defer its index without changing editor answers."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.incremental.module_unit import WholeProgram
from crank_lang.tooling.lsp_server import Analysis, Server
from crank_lang.tooling.lsp_store import BufferStore, Later, Superseded


class InitialStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.config = root / "crank.toml"
        self.config.write_text("")
        self.main, self.worker = root / "main.crk", root / "worker.crk"
        self.main.write_text('import "core:bytes"\nimport "project:worker"\nfn main() { print(worker.value()) }\n')
        self.worker.write_text('pub fn value() -> i32 { return 7 }\n')
        self.server = Server(io.BytesIO(), stores=1)
        self.control = Server(io.BytesIO(), stores=1)
        self.control.initial_store = False

    def open(self, server, path, text=None):
        server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": path.as_uri(), "text": path.read_text() if text is None else text}}})

    def query(self, server, method):
        return server.handle({"method": "textDocument/" + method, "params": {
            "textDocument": {"uri": self.main.as_uri()}, "position": {"line": 2, "character": 26}}})

    def test_one_lazy_entry_preserves_dependency_open_and_navigation(self):
        with patch.object(self.server, "_analyse", wraps=self.server._analyse) as ordinary:
            self.open(self.server, self.main)
            ordinary.assert_not_called()
        first = self.server.analyses.unfinished(str(self.main))
        self.assertIsInstance(first, Later)
        self.assertIsNone(first.made)
        self.open(self.control, self.main)
        self.assertFalse(self.control.stores.held)
        self.assertEqual(self.server.published, self.control.published)
        for server in (self.server, self.control):
            self.open(server, self.worker, "// moved\n" + self.worker.read_text())
        self.assertEqual(self.server.published, self.control.published)
        self.assertEqual(list(self.server.stores.held), [str(self.main)])
        for method in ("definition", "references", "hover"):
            expected = self.query(self.control, method)
            self.assertTrue(expected)
            self.assertEqual(self.query(self.server, method), expected)

    def test_malformed_dependency_fallback_reuses_untouched_parses(self):
        from crank_lang.frontend import modules
        from crank_lang.incremental import module_store

        valid = self.worker.read_text()
        self.worker.write_text("pub fn value( {\n")
        # Store discovery uses a stack. Let it parse the healthy dependency
        # first, then fail before checking any module.
        text = ('import "project:worker"\nimport "core:bytes"\n'
                'fn main() { print(worker.value()) }\n')
        self.open(self.control, self.main, text)
        with patch.object(module_store, "_parse_module", wraps=module_store._parse_module) as initial, \
                patch.object(modules, "_parse_module", wraps=modules._parse_module) as fallback:
            self.open(self.server, self.main, text)
        self.assertEqual(self.server.published, self.control.published)
        self.assertTrue(self.server.published[str(self.main)][str(self.worker)])
        self.assertFalse(self.server.stores.held)
        self.assertIn(self.main, [call.args[0] for call in initial.call_args_list])
        self.assertEqual([call.args[0] for call in fallback.call_args_list], [self.worker])

        # An overlay repair must rediscover the graph and use the fresh text.
        for server in (self.server, self.control):
            self.open(server, self.worker, valid)
        self.assertEqual(self.server.published, self.control.published)
        for method in ("definition", "references"):
            expected = self.query(self.control, method)
            self.assertTrue(expected)
            self.assertEqual(self.query(self.server, method), expected)

    def test_refusal_drops_store_before_dependency_open(self):
        with patch.object(BufferStore, "check_resident", side_effect=WholeProgram("unsupported")) as attempt:
            self.open(self.server, self.main)
            self.assertIsInstance(self.server.analyses.unfinished(str(self.main)), Analysis)
            self.assertFalse(self.server.stores.held)
            self.open(self.server, self.worker)
            attempt.assert_called_once()
        self.open(self.control, self.main)
        self.open(self.control, self.worker)
        self.assertEqual(self.server.published, self.control.published)

    def test_no_attempt_for_later_or_standalone_entries(self):
        with patch.object(BufferStore, "check_resident") as attempt:
            self.open(self.server, self.worker)
            self.open(self.server, self.main)
            self.open(Server(io.BytesIO()), self.main, 'fn main() {}\n')
            self.open(Server(io.BytesIO(), stores=0), self.main)
            self.config.unlink()
            self.open(Server(io.BytesIO()), self.main)
            attempt.assert_not_called()

    def test_superseded_navigation_can_resume(self):
        self.open(self.server, self.main)
        self.server.superseded = lambda: True
        with self.assertRaises(Superseded):
            self.query(self.server, "definition")
        self.server.superseded = None
        self.open(self.control, self.main)
        self.assertEqual(self.query(self.server, "definition"), self.query(self.control, "definition"))

    def test_initial_store_keeps_closed_importer_references_current_through_repair(self):
        # The editor evidence workflow opens an entry and a dependency, and
        # also expects references from a third file that was never opened.
        checks = self.main.with_name("checks.crk")
        checks.write_text('import "project:worker"\nfn check_value() -> i32 { return worker.value() }\n')
        server, ordinary = Server(io.BytesIO()), Server(io.BytesIO(), stores=0)
        for instance in (server, ordinary):
            instance.handle({"method": "initialize", "params": {"rootUri": self.main.parent.as_uri()}})
            self.open(instance, self.main)
            self.open(instance, self.worker)
        self.assertIn(str(self.main), server.stores.held)

        def navigate(missing=False):
            for method in ("definition", "references"):
                result = self.query(server, method)
                self.assertEqual(result, self.query(ordinary, method))
                if missing:
                    self.assertFalse(result)
                else:
                    expected = [self.worker] if method == "definition" else [self.main, self.worker, checks]
                    self.assertEqual({site["uri"] for site in result}, {path.as_uri() for path in expected})

        def change(text):
            for instance in (server, ordinary):
                instance.handle({"method": "textDocument/didChange", "params": {
                    "textDocument": {"uri": self.worker.as_uri()}, "contentChanges": [{"text": text}]}})
            self.assertEqual(server.published, ordinary.published)

        navigate()
        importer = server.reference_stores.held[str(checks)][0]
        moved = "// moved\n" + self.worker.read_text()
        change(moved)
        navigate()
        navigate()
        self.assertIs(server.reference_stores.held[str(checks)][0], importer)
        self.assertEqual(importer.rechecked, [])
        self.assertNotIn(str(checks), server.scanned)
        change('import "project:missing"\n' + moved)
        navigate(missing=True)
        change(moved)
        navigate()
        server.handle({"method": "textDocument/didClose", "params": {"textDocument": {"uri": self.worker.as_uri()}}})
        self.assertFalse(server.reference_stores.held)
