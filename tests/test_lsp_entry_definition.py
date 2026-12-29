"""Cold qualified calls use the checked entry before the rest of the index."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_index import IndexStore
from crank_lang.tooling.lsp_server import Inbox, Server, _COLLECT_AFTER, _idle
from crank_lang.tooling.lsp_store import Superseded


class EntryDefinitionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        (root / "crank.toml").write_text("")
        self.main, self.worker = root / "main.crk", root / "worker.crk"
        self.main.write_text('import "core:bytes"\nimport "project:worker" as work\nfn main() { print(work.value()) }\n')
        self.worker.write_text('pub fn value() -> i32 { return 7 }\n')
        self.warm, self.fresh = Server(io.BytesIO()), Server(io.BytesIO(), stores=0)
        for server in (self.warm, self.fresh):
            for path in (self.main, self.worker):
                server.handle({"method": "textDocument/didOpen", "params": {
                    "textDocument": {"uri": path.as_uri(), "text": path.read_text()}}})
        self.store = self.warm.stores.held[str(self.main)][0]

    def query(self, method="definition", column=24):
        request = {"method": "textDocument/" + method, "params": {
            "textDocument": {"uri": self.main.as_uri()}, "position": {"line": 2, "character": column},
            "context": {"includeDeclaration": True}}}
        expected = self.fresh.handle(request)
        self.assertTrue(expected)
        self.assertEqual(self.warm.handle(request), expected)
        return expected

    def change(self, text):
        for server in (self.warm, self.fresh):
            server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": {"uri": self.worker.as_uri()}, "contentChanges": [{"text": text}]}})

    def test_identical_dependency_open_reuses_the_checked_graph(self):
        checked, original = [], IndexStore._recheck

        def record(index, store, path, *args):
            if store is self.store: checked.append(path)
            return original(index, store, path, *args)

        with patch.object(IndexStore, "_recheck", record):
            self.query()
            self.assertEqual(checked, [])
            self.assertEqual(list(self.store.captured), [self.main])
            self.query("references")
            self.assertEqual(checked, [])
            self.assertFalse(self.store.captured)

    def test_dependency_move_before_first_query_drops_the_opening_spans(self):
        self.assertIsNotNone(self.store.opening)
        self.change("// moved before navigation\n" + self.worker.read_text())
        self.assertIsNone(self.store.opening)
        self.assertEqual(self.query()[0]["range"]["start"]["line"], 1)

    def test_only_entry_rechecked_until_references_require_the_graph(self):
        self.change("// moved\n" + self.worker.read_text().replace("7", "8"))
        self.assertIsNone(self.store.index)
        checked, original = [], IndexStore._recheck

        def record(index, store, path, *args):
            if store is self.store: checked.append(path)
            return original(index, store, path, *args)

        with patch.object(IndexStore, "_recheck", record):
            self.assertEqual(self.query()[0]["range"]["start"]["line"], 1)
            self.query()
            self.assertEqual(checked, [self.main])
            self.query("references")
            self.assertEqual(checked, [self.main, self.worker])
            self.assertFalse(self.store.captured)

    def test_immediate_definition_after_private_edit_precedes_idle_indexing(self):
        # The client waits for diagnostics before asking about the caller.
        # Deliver its request at the idle boundary without timing a thread.
        self.change(self.worker.read_text().replace("7", "8"))
        self.assertIsNone(self.store.opening)
        request = {"method": "textDocument/definition", "params": {
            "textDocument": {"uri": self.main.as_uri()}, "position": {"line": 2, "character": 24}}}
        inbox = Inbox()
        checked, original = [], IndexStore._recheck

        def record(index, store, path, *args):
            checked.append((store.entry, path))
            return original(index, store, path, *args)

        def arrival(seconds):
            inbox.put(request)
            return False

        with patch.object(IndexStore, "_recheck", record):
            with patch.object(inbox, "quiet", arrival):
                _idle(self.warm, inbox)
            self.assertEqual(checked, [])
            self.assertTrue(inbox.messages)
            expected = self.fresh.handle(request)
            self.assertTrue(expected)
            self.assertEqual(self.warm.handle(inbox.take()), expected)
            self.assertEqual(checked, [(self.main, self.main)])
            # When the client rests, finish the rest of the graph once.
            with patch.object(inbox, "quiet", return_value=True):
                _idle(self.warm, inbox)
            self.assertIn((self.main, self.worker), checked)
            self.query("references")
            self.assertEqual(checked.count((self.main, self.main)), 1)

    def test_queued_definition_reuses_workspace_scan_before_one_bounded_collection(self):
        # Like build_tool, several files spell the same name without
        # importing its declaration. Each discovery counts towards GC.
        for n in range(_COLLECT_AFTER - 1):
            self.worker.with_name(f"other{n}.crk").write_text(self.worker.read_text())
        self.change(self.worker.read_text().replace("7", "8"))
        self.warm.uncollected = 0
        self.query("references")
        self.assertGreaterEqual(self.warm.uncollected, _COLLECT_AFTER)
        request = {"id": 1, "method": "textDocument/definition", "params": {
            "textDocument": {"uri": self.main.as_uri()}, "position": {"line": 2, "character": 24}}}
        expected = self.fresh.handle(request)
        self.assertTrue(expected)
        inbox = Inbox()
        inbox.put(request)
        inbox.put(dict(request, id=2))
        with patch("crank_lang.tooling.lsp_server.gc.collect") as collect:
            _idle(self.warm, inbox)
            self.assertEqual(self.warm.handle(inbox.take()), expected)
            collect.assert_not_called()
            # Even a continuous stream of cheap requests cannot starve GC.
            _idle(self.warm, inbox)
            collect.assert_called_once_with()
            self.assertEqual(self.warm.uncollected, 0)
            self.assertEqual(self.warm.handle(inbox.take()), expected)

    def test_cold_lookup_collects_before_analysis_and_cancelled_lookup_never_defers(self):
        request = {"id": 1, "method": "textDocument/definition", "params": {
            "textDocument": {"uri": self.main.as_uri()}, "position": {"line": 2, "character": 24}}}
        expected = self.fresh.handle(request)
        self.warm.uncollected = _COLLECT_AFTER
        inbox = Inbox()
        inbox.put(request)
        inbox.put(dict(request, id=2))
        inbox.put({"method": "$/cancelRequest", "params": {"id": 2}})
        with patch("crank_lang.tooling.lsp_server.gc.collect") as collect:
            _idle(self.warm, inbox)
            collect.assert_not_called()
            self.assertEqual(self.warm.handle(inbox.take()), expected)
            collect.assert_called_once_with()
            self.assertEqual(self.warm.uncollected, 1)
            self.warm.uncollected = _COLLECT_AFTER
            _idle(self.warm, inbox)
            self.assertEqual(collect.call_count, 2)
            self.assertTrue(inbox.take()["cancelled"])

    def test_references_after_literal_edit_reuse_only_unchanged_dependencies(self):
        self.change(self.worker.read_text().replace("7", "8"))
        self.query()
        checked, original = [], IndexStore._recheck

        def record(index, store, path, *args):
            if store is self.store: checked.append(path)
            return original(index, store, path, *args)

        with patch.object(IndexStore, "_recheck", record):
            self.query("references")
        self.assertEqual(checked, [self.worker])
        self.assertFalse(self.store.captured)
        self.assertFalse(self.store.opening_parts)

    def test_move_replaces_capture_and_a_fault_never_uses_it(self):
        self.query()
        self.assertIn(self.main, self.store.captured)
        self.change("// moved\n\n" + self.worker.read_text())
        self.assertFalse(self.store.captured)
        self.assertEqual(self.query()[0]["range"]["start"]["line"], 2)
        self.change("pub fn value(x: i32) -> i32 { return x }\n")
        self.assertFalse(self.store.captured)
        self.assertTrue(any(self.warm.analyses.unfinished(str(self.main)).grouped.values()))
        with patch.object(IndexStore, "entry_definition") as entry:
            self.query()
            entry.assert_not_called()
        self.change(self.worker.read_text())
        self.assertEqual(self.query()[0]["range"]["start"]["line"], 0)

    def test_failed_partial_index_falls_back_and_does_not_hide_the_target(self):
        with patch.object(IndexStore, "entry_definition", side_effect=RecursionError) as entry:
            self.query()
            entry.assert_called_once()
        self.assertFalse(self.store.captured)
        self.query("references")

    def test_local_declaration_still_uses_normal_index(self):
        self.assertEqual(self.query(column=4)[0]["uri"], self.main.as_uri())
        self.assertFalse(self.store.captured)
        self.assertTrue(self.store.index.sound)

    def test_superseded_repeat_and_save_do_not_bypass_the_audit(self):
        self.query()
        self.warm.superseded = lambda: True
        with self.assertRaises(Superseded):
            self.query()
        self.warm.superseded = None
        for server in (self.warm, self.fresh):
            server.handle({"method": "textDocument/didSave", "params": {
                "textDocument": {"uri": self.main.as_uri()}}})
        self.assertFalse(self.store.captured)
        with patch.object(IndexStore, "entry_definition") as entry:
            self.query()
            entry.assert_not_called()
