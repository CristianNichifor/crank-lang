"""Check the retained memory comparison on a tiny workspace."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from crank_lang.tooling.lsp_server import Server
from crank_lang.tooling.lsp_store import Superseded
from tools.bench.benchmark_lsp import open_document
from tools.bench.profile_lsp_reference_memory import _reopen, _verify_closed, compare, replay


class ReferenceMemoryTests(unittest.TestCase):
    def runs(self, importers=("extra",), *, reopens=0):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            (workspace / "main.crk").write_text(
                'import "project:worker"\nfn main() { print(worker.value()) }\n')
            (workspace / "worker.crk").write_text("pub fn value() -> i32 { return 7 }\n")
            for name in importers:
                (workspace / f"{name}.crk").write_text(
                    f'import "project:worker"\nfn {name}() -> i32 {{ return worker.value() }}\n')
            # Keep global tracing and whole-suite collection out of unit discovery.
            with (patch("tools.bench.profile_lsp_reference_memory.tracemalloc") as tracing,
                  patch("tools.bench.profile_lsp_reference_memory.gc")):
                tracing.get_traced_memory.return_value = (123, 456)
                if reopens:
                    # Six navigation stages, dependency close, five more closes, final close.
                    traced = [123] * 7 + [95, 110, 89, 84, 88, 20]
                    tracing.get_traced_memory.side_effect = [(live, 456) for live in traced * 2]
                return tuple(replay(workspace, "worker.crk", "worker.value(", mode, reopens=reopens)
                             for mode in (False, True))

    def test_repeated_dependency_close_and_final_close(self):
        disabled, enabled = self.runs(reopens=5)
        compare("toy", disabled, enabled, reopens=5)
        for run in (disabled, enabled):
            cycles = run["cycles"]
            self.assertEqual(cycles["after_close_bytes"], [95, 110, 89, 84, 88])
            self.assertEqual(cycles["last_minus_first_bytes"], -7)
            self.assertEqual(cycles["all_closed"]["bytes"], 20)
            self.assertEqual(cycles["all_closed"]["importers"], 0)

            for field, value, reason in (
                ("after_close_bytes", [95, 88], "expected 5"),
                ("after_close_bytes", [95, -1, 89, 84, 88], "invalid live bytes"),
                ("last_minus_first_bytes", 7, "inconsistent change"),
                ("all_closed", dict(cycles["all_closed"], importers=1), "retained an importer"),
            ):
                with patch.dict(cycles, {field: value}), self.assertRaisesRegex(ValueError, reason):
                    compare("toy", disabled, enabled, reopens=5)

    def test_reopen_rejects_stale_location_or_missing_importer(self):
        opened = {"definition": {"locations": [1]}, "references": {"locations": [1, 2]}}
        server = Mock()
        server.reference_stores.held = {}
        server.locations.side_effect = [[1], [1], [1], [1, 2]]
        with self.assertRaisesRegex(ValueError, "references locations changed"):
            _reopen(server, "file:///test", "", opened, True)
        with self.assertRaisesRegex(AssertionError, "importer count"):
            _reopen(server, "file:///test", "", opened, True)

    def test_close_checks_open_entry_caches_without_finishing_analyses(self):
        server = Mock(documents={}, analyses={}, last_good={}, published={})
        server.reference_stores.held = {}
        server.stores.held = {}
        for entries in (server.stores.held, server.analyses, server.last_good, server.published):
            with patch.dict(entries, {"worker.crk": object()}):
                with self.assertRaisesRegex(AssertionError, "closed entry retained"):
                    _verify_closed(server, set())

    def test_compare_importer_lifetime_and_locations(self):
        disabled, enabled = self.runs()
        samples = compare("toy", disabled, enabled)
        self.assertEqual(list(samples["enabled"]),
                         ["open", "edit 1", "edit 2", "edit 3", "edit 4", "unchanged", "closed"])
        for label in ("open", "edit 1", "unchanged"):
            self.assertEqual(samples["disabled"][label]["ordinary_entries"], 1)
            self.assertEqual(samples["enabled"][label]["ordinary_entries"], 0)
            self.assertEqual(samples["enabled"][label]["importer"], "extra.crk")
        self.assertEqual(samples["enabled"]["closed"]["bytes"], 123)
        self.assertIsNone(samples["enabled"]["closed"]["importer"])
        with self.assertRaisesRegex(AssertionError, "open expected 1 retained"):
            compare("toy", disabled, disabled)
        enabled["profile"]["unchanged"]["references"]["locations"].pop()
        with self.assertRaisesRegex(ValueError, "references"):
            compare("toy", disabled, enabled)

    def test_second_importer_keeps_an_ordinary_entry_and_matching_locations(self):
        disabled, enabled = self.runs(("extra", "second"))
        samples = compare("toy", disabled, enabled)
        for label in ("open", "edit 1", "unchanged"):
            self.assertEqual(samples["disabled"][label]["ordinary_entries"], 2)
            self.assertEqual(samples["enabled"][label]["ordinary_entries"], 1)
            self.assertEqual(samples["enabled"][label]["importer"], "extra.crk")
        locations = enabled["profile"]["open"]["references"]["locations"]
        self.assertEqual({site["path"] for site in locations},
                         {"main.crk", "worker.crk", "extra.crk", "second.crk"})

    def test_reject_recreated_store_rescan_and_missing_eviction(self):
        disabled, enabled = self.runs()
        first = enabled["profile"]["first_valid_edit"]["references"]
        with patch.dict(first["retained"], store_turn=1):
            with self.assertRaisesRegex(AssertionError, "did not reuse"):
                compare("toy", disabled, enabled)
        with patch.dict(first["workspace_entries"], {"extra.crk": {"calls": 1}}):
            with self.assertRaisesRegex(AssertionError, "ordinary rescan"):
                compare("toy", disabled, enabled)
        with patch.dict(enabled["closed"], importers=1):
            with self.assertRaisesRegex(AssertionError, "closed expected 0 retained"):
                compare("toy", disabled, enabled)


class EditorReopenTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.main = self.root / "main.crk"
        self.worker = self.root / "worker.crk"
        self.extra = self.root / "extra.crk"
        self.main.write_text('import "project:worker"\nfn main() { print(worker.value()) }\n')
        self.worker.write_text("pub fn value() -> i32 { return 7 }\n")
        self.extra.write_text('import "project:worker"\nfn extra() -> i32 { return worker.value() }\n')
        self.document = {"uri": self.worker.as_uri()}
        self.query = {"textDocument": {"uri": self.main.as_uri()},
                      "position": {"line": 1, "character": self.main.read_text().splitlines()[1].index("value")}}

    def session(self, stores=2):
        server = Server(io.BytesIO(), stores=stores)
        server.handle({"method": "initialize", "params": {"rootUri": self.root.as_uri()}})
        server.handle({"method": "textDocument/didOpen",
                       "params": open_document(self.main.as_uri(), self.main.read_text())})
        return server

    def open_worker(self, server, text):
        server.handle({"method": "textDocument/didOpen", "params": open_document(self.worker.as_uri(), text)})

    def compare_fresh(self, server, text, *, error=False):
        fresh = self.session(stores=0)
        if text is not None:
            self.open_worker(fresh, text)
        self.assertEqual(server.published, fresh.published)
        self.assertEqual(any(items for group in fresh.published.values() for items in group.values()), error)
        for method in ("definition", "references"):
            request = {"method": "textDocument/" + method, "params": self.query}
            expected = fresh.handle(request)
            self.assertEqual(server.handle(request), expected)
            if not error:
                self.assertEqual(len(expected), 1 if method == "definition" else 3)

    def test_interrupted_importer_then_edit_undo_and_close_five_times(self):
        server = self.session()
        original = self.worker.read_text()
        for cycle in range(1, 6):
            with self.subTest(cycle=cycle):
                self.open_worker(server, original)
                self.compare_fresh(server, original)
                moved = "\n" * cycle + original
                broken = moved.replace("return 7", "return true")
                for text in (moved, broken, original):
                    server.handle({"method": "textDocument/didChange", "params": {
                        "textDocument": self.document, "contentChanges": [{"text": text}]}})
                    if text == moved:
                        with patch.object(server, "superseded", return_value=True), self.assertRaises(Superseded):
                            server._importer_references(str(self.extra))
                    self.compare_fresh(server, text, error=text == broken)
                server.handle({"method": "textDocument/didClose", "params": {"textDocument": self.document}})
                _verify_closed(server, {str(self.main)})
                self.compare_fresh(server, None)
        server.handle({"method": "textDocument/didClose", "params": {"textDocument": self.query["textDocument"]}})
        _verify_closed(server, set())
