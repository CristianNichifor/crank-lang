"""Private copies of loader syntax for open entries and unopened importers."""
from hashlib import sha256
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import _TASK_FORMS_PARSED
from crank_lang.incremental import module_store
from crank_lang.tooling.lsp_server import Server
from crank_lang.tooling.lsp_store import BufferStore, EditorParseCache, NeedsWhole


class EditorParseReuseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.entry = self.root / "main.crk"
        self.worker = self.root / "worker.crk"
        self.source = "pub fn answer() -> i32 { return 7 }\n"
        self.cache = EditorParseCache(max_entries=2)
        self.buffers = {}
        self.store = BufferStore(self.entry, self.buffers)
        self.store.parse_cache = self.cache
        self.store.sources, self.store.texts, self.store.digests = {}, {}, {}
        self.addCleanup(_TASK_FORMS_PARSED.__setitem__, 0, _TASK_FORMS_PARSED[0])

    def parse(self, path, source):
        self.buffers[str(path)] = source
        self.store._text(path)
        return self.store._parse(path)

    def test_first_open_consumes_only_the_preview_of_its_exact_text(self):
        from crank_lang.tooling import lsp_store
        text = 'import "core:bytes"\nimport "project:worker"\nfn main() { print(worker.answer()) }\n'
        self.entry.write_text(text)
        self.worker.write_text(self.source)
        (self.root / "crank.toml").write_text("")
        document = {"uri": self.entry.as_uri(), "version": 1, "text": text}
        message = {"method": "textDocument/didOpen", "params": {"textDocument": document}}
        server, fresh = Server(io.BytesIO()), Server(io.BytesIO(), stores=0)
        server.handle({"method": "initialize", "params": {
            "capabilities": {"experimental": {"crankSyntaxDiagnostics": True}}}})
        with patch.object(lsp_store, "clone_ast", wraps=lsp_store.clone_ast) as clone:
            server.handle(message)
            clone.assert_not_called()
        self.assertIn(str(self.entry), server.stores.held)
        self.assertEqual(server.parse_cache.store_hits, 1)
        self.assertNotIn(str(self.entry), server.parse_cache._by_path)
        self.assertIsNone(server.parse_cache.edit_copy)
        fresh.handle(message)
        self.assertEqual(server.published, fresh.published)
        for method in ("definition", "references"):
            request = {"method": "textDocument/" + method, "params": {
                "textDocument": document, "position": {"line": 2, "character": 26}}}
            expected = fresh.handle(request)
            self.assertTrue(expected)
            self.assertEqual(server.handle(request), expected)
        for edit in (text.replace("answer", "missing"), text):
            for instance in (server, fresh):
                instance.handle({"method": "textDocument/didChange", "params": {
                    "textDocument": {"uri": self.entry.as_uri()}, "contentChanges": [{"text": edit}]}})
            self.assertEqual(server.published, fresh.published)
            self.assertEqual(bool(server.published[str(self.entry)][str(self.entry)]), edit != text)

    def test_offered_preview_is_consumed_once_and_never_for_the_wrong_digest(self):
        self.cache.preflight(self.entry, self.source)
        self.cache.offer_opening(str(self.entry))
        new = self.source.replace("7", "8")
        self.assertIsNone(self.cache.for_store(self.entry, sha256(new.encode()).hexdigest()))
        digest = sha256(self.source.encode()).hexdigest()
        tree = self.cache.for_store(self.entry, digest)
        tree.children.clear()
        self.assertIsNone(self.cache.for_store(self.entry, digest))
        self.assertTrue(self.cache.parse(self.entry, self.source).children)

    def test_module_copies_do_not_share_loader_or_checker_mutations(self):
        original = self.cache.parse(self.worker, self.source)
        original.children.clear()
        first = self.parse(self.worker, self.source)
        first.children[0].attrs["mutated"] = True
        first.children[0].value = "renamed"
        for next_tree in (self.parse(self.worker, self.source), self.cache.parse(self.worker, self.source)):
            self.assertEqual(next_tree.children[0].value, "answer")
            self.assertNotIn("mutated", next_tree.children[0].attrs)
        self.assertEqual((self.cache.store_hits, self.cache.store_misses), (2, 0))

    def test_wrong_path_revision_and_eviction_use_the_parser_without_filling(self):
        self.cache.parse(self.worker, self.source)
        other = self.parse(self.entry, self.source)
        self.assertEqual(other.children[0].token.file, str(self.entry))
        self.assertEqual(self.parse(self.worker, "\n" + self.source).children[0].token.line, 2)
        self.assertEqual(self.parse(self.worker, self.source).children[0].token.line, 1)
        self.cache.parse(self.entry, self.source)
        self.cache.parse(self.root / "third.crk", self.source)
        self.parse(self.worker, self.source)
        self.assertEqual((self.cache.store_hits, self.cache.store_misses), (1, 3))

    def test_disk_newline_decoding_does_not_normalize_a_buffer(self):
        windows = self.source.replace("\n", "\r\n")
        self.worker.write_bytes(windows.encode())
        self.cache.parse(self.worker, self.source)
        self.store._text(self.worker)
        self.store._parse(self.worker)
        self.parse(self.worker, windows)
        self.assertEqual((self.cache.store_hits, self.cache.store_misses), (1, 1))

    def test_task_marker_tracks_each_snapshot_even_if_already_set(self):
        task = "fn ignore(clock: time.Clock) {}\n"
        _TASK_FORMS_PARSED[0] = True
        self.cache.parse(self.entry, task)
        self.cache.parse(self.worker, self.source)
        self.assertTrue(_TASK_FORMS_PARSED[0])
        _TASK_FORMS_PARSED[0] = False
        self.parse(self.entry, task)
        self.assertTrue(_TASK_FORMS_PARSED[0])
        self.parse(self.worker, self.source)
        self.assertEqual(self.store.tasks, {self.entry})
        self.cache.parse(self.entry, self.source)
        self.parse(self.entry, self.source)
        self.assertFalse(self.store.tasks)
        self.assertEqual(self.cache.store_hits, 3)

    def test_discarded_store_transfers_only_matching_unchecked_syntax(self):
        task = "fn ignore(clock: time.Clock) {}\n"
        self.cache.parse(self.root / "older.crk", self.source)
        self.store.parsed = {self.entry: self.parse(self.entry, task),
                             self.worker: self.parse(self.worker, self.source)}
        self.cache.take_unchecked(self.store)
        self.assertFalse(self.store.parsed)
        self.assertEqual(len(self.cache._entries), 2)
        _TASK_FORMS_PARSED[0] = False
        self.cache.parse(self.entry, task)
        self.assertTrue(_TASK_FORMS_PARSED[0])
        self.cache.parse(self.worker, self.source).children.clear()
        self.assertEqual(self.cache.parse(self.worker, self.source).children[0].value, "answer")
        self.assertEqual(self.cache.hits, 3)
        changed = self.cache.parse(self.worker, self.source.replace("answer", "updated"))
        self.assertEqual(changed.children[0].value, "updated")
        self.assertEqual(self.cache.hits, 3)

    def test_edit_copy_matches_one_path_and_revision_and_preserves_task_marker(self):
        source = "fn ignore(clock: time.Clock) {}\n"
        digest = sha256(source.encode()).hexdigest()
        tree = self.parse(self.worker, source)
        self.cache.offer_edit(self.worker, digest, tree, True)
        tree.children.clear()
        self.assertIsNone(self.cache.for_store(self.entry, digest))
        self.assertIsNone(self.cache.for_store(self.worker, sha256(self.source.encode()).hexdigest()))
        _TASK_FORMS_PARSED[0] = False
        self.assertEqual(self.cache.for_store(self.worker, digest).children[0].value, "ignore")
        self.assertTrue(_TASK_FORMS_PARSED[0])
        self.assertIsNone(self.cache.for_store(self.worker, digest))
        self.assertFalse(self.cache._entries)
        with patch("crank_lang.tooling.lsp_store.clone_ast", side_effect=RecursionError):
            self.cache.offer_edit(self.worker, digest, tree, True)
        self.assertIsNone(self.cache.edit_copy)

    def test_copy_recursion_falls_back_to_fresh_parse(self):
        self.cache.parse(self.worker, self.source)
        with patch.object(self.cache, "_restore", side_effect=RecursionError):
            self.assertEqual(self.parse(self.worker, self.source).children[0].value, "answer")
        self.parse(self.worker, self.source)
        self.assertEqual((self.cache.store_hits, self.cache.store_misses), (0, 2))

    def test_edit_and_both_indexes_reuse_preflight_then_observe_disk_change(self):
        self.worker.write_text(self.source)
        extra = self.root / "extra.crk"
        importer = "import worker.{answer}\nfn main() { print(answer()) }\n"
        self.entry.write_text(importer)
        extra.write_text(importer)
        server = Server(io.BytesIO())
        for path in (self.entry, self.worker):
            server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": path.as_uri(), "text": path.read_text()}}})
        request = {"method": "textDocument/references", "params": {
            "textDocument": {"uri": self.entry.as_uri()}, "position": {"line": 1, "character": 20}}}
        self.assertEqual(len(server.handle(request)), 5)

        with patch.object(module_store, "_parse_module", wraps=module_store._parse_module) as parse:
            server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": {"uri": self.worker.as_uri()}, "contentChanges": [{"text": "\n" + self.source}]}})
            after = server.handle(request)
            self.assertEqual(len(after), 5)
            self.assertEqual([item["range"]["start"]["line"] for item in after if item["uri"] == self.worker.as_uri()], [1])
            self.assertIn(str(extra), server.reference_stores.held)
            self.assertIn(str(self.entry), server.stores.held)
            self.assertGreater(server.parse_cache.store_hits, 0)
            paths = [call.args[0] for call in parse.call_args_list]
            self.assertTrue({self.entry, self.worker, extra}.isdisjoint(paths))
            extra.write_text("\n" + importer)
            refreshed = server.handle(request)
            self.assertIn(extra, [call.args[0] for call in parse.call_args_list])
            self.assertEqual([item["range"]["start"]["line"] for item in refreshed if item["uri"] == extra.as_uri()], [1, 2])

    def test_error_text_summary_requires_matching_path_text_and_no_shadow(self):
        source = 'fn show() { print(error_message(Error.Empty)) } // error_name\n'
        digest = sha256(source.encode()).hexdigest()
        tree = self.cache.parse(self.worker, source)
        tree.children.clear()
        with patch.object(self.cache, "_restore", side_effect=AssertionError):
            names = self.cache.cached_error_text_uses(self.worker, digest)
            self.assertEqual(names, {"error_message"})
            self.assertIsNone(self.cache.cached_error_text_uses(self.entry, digest))
            names.clear()
            self.assertEqual(self.cache.cached_error_text_uses(self.worker, digest), {"error_message"})
        shadow = "fn error_message() {}\n"
        self.cache.preflight(self.worker, shadow)
        self.assertIsNone(self.cache.cached_error_text_uses(self.worker, digest))
        with self.assertRaises(NeedsWhole):
            self.cache.cached_error_text_uses(self.worker, sha256(shadow.encode()).hexdigest())
