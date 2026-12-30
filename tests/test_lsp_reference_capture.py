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

    def test_program_wide_error_text_declarations_complete_captured_dependency(self):
        self.source += 'pub error Error { Empty = "nothing here" }\n'
        self.checks.write_text(self.checks.read_text().replace("wrap, answer", "wrap, answer, Error")
                               + "fn message() { print(error_message(Error.Empty)) }\n")
        self.move(1)
        captured = []
        original = IndexStore.index

        def observe(index, store, *args):
            if isinstance(store, ReferenceStore):
                captured.extend(store.captured)
            return original(index, store, *args)

        with patch.object(IndexStore, "index", observe), self.observe_rechecks() as rechecked:
            self.assertEqual(self.references(self.server, 1), self.references(self.fresh, 1))
        self.assertCountEqual(captured, [self.library, self.checks])
        self.assertEqual(rechecked, [])
        params = {"textDocument": self.document, "position": {"line": 3, "character": 11}}
        expected = self.fresh.references(params)
        self.assertTrue(any(site["uri"] == self.checks.as_uri() for site in expected))
        self.assertEqual(self.server.references(params), expected)

    def test_generated_helper_parameter_with_a_source_site_still_rechecks(self):
        self.source += 'pub error Error { Empty = "nothing here" } // e\n'
        self.checks.write_text(self.checks.read_text().replace("wrap, answer", "wrap, answer, Error")
                               + "fn message() { print(error_message(Error.Empty)) }\n")
        self.move(1)
        with self.observe_rechecks() as rechecked:
            self.assertEqual(self.references(self.server, 1), self.references(self.fresh, 1))
        self.assertEqual(rechecked, [self.library])

    def test_error_enum_without_text_calls_keeps_its_capture(self):
        self.source += 'pub error Error { Empty = "nothing here" }\n'
        self.move(1)
        with self.observe_rechecks() as rechecked:
            self.assertEqual(self.references(self.server, 1), self.references(self.fresh, 1))
        self.assertEqual(rechecked, [])
        self.assertIn(str(self.library), self.server.reference_stores.held[str(self.checks)][0].index.sound)

    def test_skip_unrelated_joins_and_revisit_import_lists_after_disk_edit(self):
        helper = self.root / "helper.crk"
        helper.write_text("pub fn unrelated() -> i32 { return 3 }\n")
        self.checks.write_text('import "project:helper"\nimport "project:library" as lib\n'
                               "fn use_number() -> i32 { return lib.answer() + helper.unrelated() }\n")
        # No import list needs a program-wide lookup. The helper is checked
        # and its body indexed, but none of its occurrences target library.
        with patch.object(Server, "_importable", wraps=Server._importable) as lookup:
            for _ in range(2):
                self.assertEqual(len(self.references(self.server, 2)), 2)
            lookup.assert_not_called()
        store = self.server.reference_stores.held[str(self.checks)][0]
        self.assertIn(str(helper), store.index.sound)
        self.assertNotIn(str(helper), store.index.joined)
        self.assertIn(str(self.checks), store.index.joined)

        # The imported name is a reference even without a call in the helper.
        helper.write_text("import library.{answer}\npub fn unrelated() -> i32 { return 3 }\n")
        expected = self.references(self.fresh, 2)
        self.assertEqual(len(expected), 3)
        self.assertEqual(self.references(self.server, 2), expected)
        # Import occurrences alone no longer require a body join.
        self.assertNotIn(str(helper), store.index.joined)

        # A subsequent body reference must still bring the helper into the join.
        helper.write_text("import library.{answer}\npub fn unrelated() -> i32 { return answer() }\n")
        expected = self.references(self.fresh, 2)
        self.assertEqual(len(expected), 4)
        self.assertEqual(self.references(self.server, 2), expected)
        self.assertIn(str(helper), store.index.joined)

    def test_relocation_keeps_file_edges_and_moves_the_target(self):
        self.assertEqual(self.references(self.server, 2), self.references(self.fresh, 2))
        store = self.server.reference_stores.held[str(self.checks)][0]
        before = store.index.sound[str(self.checks)].now
        self.assertIn(str(self.checks), before.reads[str(self.library)])
        self.move(2)
        self.assertEqual(self.references(self.server, 3), self.references(self.fresh, 3))
        after = store.index.sound[str(self.checks)].now
        self.assertIsNot(before, after)
        self.assertIs(before.reads, after.reads)
        self.assertNotEqual(before.files, after.files)

    def test_selecting_by_target_file_preserves_every_resolved_occurrence(self):
        for edit in (1, 2):
            self.move(edit)
            self.assertEqual(self.references(self.server, edit), self.references(self.fresh, edit))
            index = self.server._importer_references(str(self.checks)).index

            def targeting(occurrences, file):
                return [(path, start, end, site) for path, items in occurrences for start, end, _, site in items
                        if site is not None and site[0] == file]

            for file in index.sources:
                self.assertEqual(targeting(index.uses(file), file), targeting(index.uses(), file))

    def test_local_helpers_cover_all_enums_without_rechecking_the_importer(self):
        self.checks.write_text(self.checks.read_text()
                               + 'type Pair(comptime T: Type) { value: T }\n'
                               + 'error Error { Empty = "nothing here" }\n'
                               + 'error More { Failed = "failed" }\n'
                               + 'fn show() { print(error_message(Error.Empty), error_name(More.Failed)) }\n')
        with self.observe_rechecks() as rechecked:
            self.assertEqual(self.references(self.server, 1), self.references(self.fresh, 1))
        self.assertEqual(rechecked, [])
        store = self.server.reference_stores.held[str(self.checks)][0]
        self.assertEqual(store.index.texts, {"error_name", "error_message"})

    def test_new_helper_in_an_importer_completes_existing_dependency_helpers(self):
        self.source += ('pub error Error { Empty = "nothing here" }\n'
                        'fn show() { print(error_message(Error.Empty)) }\n'
                        '// error_name does not add a declaration\n')
        self.checks.write_text(self.checks.read_text().replace("wrap, answer", "wrap, answer, Error")
                               + 'type Pair(comptime T: Type) { value: T }\n'
                               + 'fn describe() { print(error_name(Error.Empty)) }\n')
        self.move(1)
        with self.observe_rechecks() as rechecked:
            self.assertEqual(self.references(self.server, 1), self.references(self.fresh, 1))
        self.assertEqual(rechecked, [])
        store = self.server.reference_stores.held[str(self.checks)][0]

        def check_helpers(count):
            for form in store.index.sound[str(self.library)].own.nodes:
                names = [node.value for node in form if node.attrs.get("error_text")]
                self.assertEqual(len(names), count)
                self.assertEqual(len(set(names)), count)

        check_helpers(2)
        self.checks.write_text(self.checks.read_text().replace("error_name(", "error_message("))
        self.move(2)
        with self.observe_rechecks() as rechecked:
            self.assertEqual(self.references(self.server, 2), self.references(self.fresh, 2))
        self.assertEqual(rechecked, [])
        check_helpers(1)
