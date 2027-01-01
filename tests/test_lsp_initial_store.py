"""The first application entry can defer its index without changing editor answers."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.lockfile import lock_command
from crank_lang.incremental.module_unit import WholeProgram
from crank_lang.tooling.lsp_index import IndexStore, _Sink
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

    def test_first_open_reuses_resolved_calls_without_changing_answers(self):
        from crank_lang.semantics import self_recursion
        self.worker.write_text("fn read_value() -> i32 { return 7 }\npub fn value() -> i32 { return read_value() }\n")
        original = self_recursion.mutual_recursion
        reused = []

        def observe(functions, *, settled_calls):
            for name, calls in settled_calls.items():
                self.assertEqual(calls, self_recursion._callees(functions[name], functions) - {name})
                if calls: reused.append(name)
            return original(functions, settled_calls=settled_calls)

        with patch.object(self_recursion, "mutual_recursion", observe):
            self.open(self.server, self.main)
        self.assertIn("main", reused)
        self.assertIsInstance(self.server.analyses.unfinished(str(self.main)), Later)
        with patch.object(self_recursion, "mutual_recursion", lambda f, **kw: original(f)):
            self.open(self.control, self.main)
        self.assertEqual(self.server.published, self.control.published)
        for method in ("definition", "references", "hover"):
            self.assertEqual(self.query(self.server, method), self.query(self.control, method))

    def test_one_capture_source_map_covers_the_graph_and_expires(self):
        maps, original = [], _Sink.__init__

        def observe(sink, sources, file, texts):
            maps.append(sources)
            self.assertIn(file, sources)
            original(sink, sources, file, texts)

        with patch.object(_Sink, "__init__", observe):
            self.open(self.server, self.main)
        store = self.server.stores.held[str(self.main)][0]
        self.assertGreater(len(maps), 2)
        self.assertTrue(all(sources is maps[0] for sources in maps))
        self.assertEqual(maps[0], {str(path): text for path, text in store.sources.items()})
        self.assertIsNone(store.capture_sources)
        self.assertTrue(all(not capture[0].sources for _, capture in store.opening_parts.values()))
        self.open(self.server, self.worker, "// moved\n" + self.worker.read_text())
        current = self.server.analyses.unfinished(str(self.main))
        self.assertIs(current.sources, current.texts)
        self.assertNotEqual(current.sources[str(self.worker)], maps[0][str(self.worker)])
        self.assertEqual(self.query(self.server, "definition")[0]["range"]["start"]["line"], 1)
        self.assertIs(store.captured[self.main][0].sources, current.sources)
        self.assertTrue(self.query(self.server, "references"))
        self.assertFalse(store.opening_parts)

    def test_generic_opening_skips_plain_headers_until_last_template_is_removed(self):
        generic = 'type Box(comptime T: Type) { x: T }\n' + self.worker.read_text()
        self.worker.write_text(generic)
        self.server = Server(io.BytesIO(), stores=2)
        fresh = Server(io.BytesIO(), stores=0)
        for server in (self.server, fresh):
            self.open(server, self.main)
        store = self.server.stores.held[str(self.main)][0]
        captures = [part for _, part in store.opening_parts.values()]
        self.assertTrue(any(generic_check for _, _, generic_check, _ in captures))
        for _, forms, generic_check, _ in captures:
            self.assertEqual(len(forms), 2 if generic_check else 3)

        def compare():
            for method in ("references", "definition"):
                expected = self.query(fresh, method)
                self.assertTrue(expected)
                self.assertEqual(self.query(self.server, method), expected)
            self.assertFalse(self.server.analyses.unfinished(str(self.main)).whole)

        compare()
        for server in (self.server, fresh):
            self.open(server, self.worker)
            server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": {"uri": self.main.as_uri()},
                "contentChanges": [{"text": self.main.read_text().replace('import "core:bytes"', '')}]}})
        compare()
        self.assertTrue(store.index.sound[str(self.worker)].generic)
        for server in (self.server, fresh):
            server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": {"uri": self.worker.as_uri()},
                "contentChanges": [{"text": generic.split("\n", 1)[1]}]}})
        compare()
        self.assertTrue(all(len(part.own.nodes) == 3 for part in store.index.sound.values()))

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

    def test_opening_a_dependency_checks_its_entry_and_shares_current_parts(self):
        helper = self.worker.with_name("helper.crk")
        helper.write_text("pub fn amount() -> i32 { return 7 }\n")
        self.worker.write_text('import "project:helper"\npub fn value() -> i32 { return helper.amount() }\n')
        server, fresh = Server(io.BytesIO(), stores=2), Server(io.BytesIO(), stores=0)
        self.open(server, self.main)
        with patch.object(server, "_analyse", side_effect=AssertionError("unexpected whole check")):
            self.open(server, self.worker)
        for file in (self.main, self.worker): self.open(fresh, file)
        main = server.stores.held[str(self.main)][0]
        worker = server.stores.held[str(self.worker)][0]
        self.assertEqual(worker.rechecked, [str(self.worker)])
        self.assertEqual(server.published, fresh.published)
        self.assertEqual(self.query(server, "references"), self.query(fresh, "references"))
        before, after = main.index.sound[str(helper)], worker.index.sound[str(helper)]
        self.assertIsNot(before, after)
        self.assertIs(before.part, after.part)
        self.assertIsNot(before.module, after.module)
        # A private dependency edit must still refresh both graphs.
        for instance in (server, fresh):
            self.open(instance, helper, "// moved\n" + helper.read_text())
        params = {"textDocument": {"uri": self.worker.as_uri()}, "position": {"line": 1, "character": 39}}
        expected = fresh.definition(params)
        self.assertEqual(expected[0]["range"]["start"]["line"], 1)
        self.assertEqual(server.definition(params), expected)

    def test_reopening_dependency_after_navigation_rechecks_only_its_entry(self):
        helper = self.worker.with_name("helper.crk")
        helper.write_text("pub fn amount() -> i32 { return 7 }\n")
        self.worker.write_text('import "project:helper"\npub fn value() -> i32 { return helper.amount() }\n')
        server = Server(io.BytesIO(), stores=2)
        for file in (self.main, self.worker): self.open(server, file)
        original = self.worker.read_text()
        for source in ("// edit\n" + original, original):
            server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": {"uri": self.worker.as_uri()}, "contentChanges": [{"text": source}]}})
            self.assertTrue(self.query(server, "references"))
        for change in (False, True):
            server.handle({"method": "textDocument/didClose", "params": {
                "textDocument": {"uri": self.worker.as_uri()}}})
            self.assertNotIn(str(self.worker), server.stores.held)
            self.assertTrue(self.query(server, "references"))
            if change: helper.write_text("// moved\n" + helper.read_text())
            self.open(server, self.worker)
            worker = server.stores.held[str(self.worker)][0]
            self.assertEqual(set(worker.rechecked), {str(self.worker), str(helper)} if change else {str(self.worker)})
            fresh = Server(io.BytesIO(), stores=0)
            for file in (self.main, self.worker): self.open(fresh, file)
            self.assertEqual(server.published, fresh.published)
            self.assertEqual(self.query(server, "references"), self.query(fresh, "references"))
            query = {"method": "textDocument/definition", "params": {
                "textDocument": {"uri": self.worker.as_uri()}, "position": {"line": 1, "character": 39}}}
            result = server.handle(query)
            self.assertEqual(result, fresh.handle(query))
            self.assertEqual(result[0]["range"]["start"]["line"], int(change))

    def test_resident_edit_and_undo_parse_once_but_check_both_graphs(self):
        from crank_lang.incremental import module_store
        original = 'import "core:bytes"\n' + self.worker.read_text()
        self.worker.write_text(original)
        server = Server(io.BytesIO(), stores=2)
        for file in (self.main, self.worker): self.open(server, file)
        for source in (original.replace("7", "8"), original, original + 'test "entry" { missing() }\n', original):
            with patch.object(module_store, "_parse_module", wraps=module_store._parse_module) as parse:
                server.handle({"method": "textDocument/didChange", "params": {
                    "textDocument": {"uri": self.worker.as_uri()}, "contentChanges": [{"text": source}]}})
            self.assertEqual([call.args[0] for call in parse.call_args_list].count(self.worker), 1)
            self.assertIsNone(server.parse_cache.edit_copy)
            self.assertIsNone(server.parse_cache.share_edit)
            fresh = Server(io.BytesIO(), stores=0)
            self.open(fresh, self.main)
            self.open(fresh, self.worker, source)
            self.assertEqual(server.published, fresh.published)
            self.assertEqual(bool(server.published[str(self.worker)][str(self.worker)]), "missing" in source)
            self.assertFalse(any(server.published[str(self.main)].values()))
            for method in ("references", "definition"):
                self.assertEqual(self.query(server, method), self.query(fresh, method))

    def test_interrupted_refresh_discards_unclaimed_syntax(self):
        self.worker.write_text('import "core:bytes"\n' + self.worker.read_text())
        server = Server(io.BytesIO(), stores=2)
        for file in (self.main, self.worker): self.open(server, file)
        original = server._update_diagnostics

        def interrupt(*args, **kwargs):
            original(*args, **kwargs)
            self.assertIsNotNone(server.parse_cache.edit_copy)
            raise Superseded

        with patch.object(server, "_update_diagnostics", interrupt), self.assertRaises(Superseded):
            server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": {"uri": self.worker.as_uri()},
                "contentChanges": [{"text": self.worker.read_text().replace("7", "8")}]}})
        self.assertIsNone(server.parse_cache.edit_copy)
        self.assertIsNone(server.parse_cache.share_edit)

    def test_first_edit_of_open_dependency_supplies_its_own_reference_spans(self):
        self.worker.write_text('import "core:bytes"\n' + self.worker.read_text())
        server, fresh = Server(io.BytesIO(), stores=2), Server(io.BytesIO(), stores=0)
        edited = "// first edit\n" + self.worker.read_text().replace("7", "8")
        for instance in (server, fresh):
            self.open(instance, self.main)
            self.open(instance, self.worker)
            instance.handle({"method": "textDocument/didChange", "params": {
                "textDocument": {"uri": self.worker.as_uri()}, "contentChanges": [{"text": edited}]}})
        worker = server.stores.held[str(self.worker)][0]
        main = server.stores.held[str(self.main)][0]
        self.assertEqual(worker.rechecked, [str(self.worker)])
        self.assertEqual(list(worker.captured), [self.worker])
        self.assertIsNotNone(main.prior_entry)
        self.assertIsNot(main.opening_parts[self.worker][1][0], worker.captured[self.worker][0])
        self.assertEqual(server.published, fresh.published)
        checked = []
        original = IndexStore._recheck

        def observe(index, store, path, *args):
            checked.append((store.entry.name, path.name))
            return original(index, store, path, *args)

        expected = self.query(fresh, "references")
        self.assertEqual(len(expected), 2)
        with patch.object(IndexStore, "_recheck", observe):
            self.assertEqual(self.query(server, "references"), expected)
        self.assertEqual(checked, [])
        self.assertIsNone(main.prior_entry)
        for file in (self.main, self.worker):
            self.assertFalse(server.analyses.unfinished(str(file)).whole)
        self.assertFalse(worker.captured)
        definition = self.query(fresh, "definition")
        self.assertEqual(definition[0]["range"]["start"]["line"], 2)
        self.assertEqual(self.query(server, "definition"), definition)

    def test_first_edit_after_included_errors_reuses_only_unchanged_variant_tokens(self):
        source = ('import "core:bytes"\npub error Error { First = "first", Missing = "missing" }\n'
                  + self.worker.read_text())
        self.worker.write_text(source)
        self.main.write_text(self.main.read_text()
                             + 'type Box(comptime T: Type) { x: T }\n'
                             + 'error Failure { include worker.Error }\n'
                             + 'fn show() { print(error_message(Failure.Missing)) }\n')
        # Both edits keep the compiler's entry. A newline in place of
        # a space preserves byte offsets but moves the second variant.
        for moved in (False, True):
            with self.subTest(moved=moved):
                edited = source.replace("7", "8")
                if moved: edited = edited.replace(", Missing", ",\nMissing")
                server, fresh = Server(io.BytesIO(), stores=2), Server(io.BytesIO(), stores=0)
                for instance in (server, fresh):
                    self.open(instance, self.main)
                    self.open(instance, self.worker)
                    instance.handle({"method": "textDocument/didChange", "params": {
                        "textDocument": {"uri": self.worker.as_uri()}, "contentChanges": [{"text": edited}]}})
                main = server.stores.held[str(self.main)][0]
                self.assertIsNotNone(main.prior_entry)
                checked = []
                original = IndexStore._recheck

                def observe(index, store, path, *args):
                    checked.append(path)
                    return original(index, store, path, *args)

                expected = self.query(fresh, "references")
                with patch.object(IndexStore, "_recheck", observe):
                    self.assertEqual(self.query(server, "references"), expected)
                self.assertEqual(checked, [self.main] if moved else [])
                self.assertFalse(server.analyses.unfinished(str(self.main)).whole)
                params = {"textDocument": {"uri": self.main.as_uri()}, "position": {"line": 5, "character": 42}}
                for method in ("definition", "references", "hover"):
                    request = {"method": "textDocument/" + method, "params": params}
                    expected = fresh.handle(request)
                    self.assertTrue(expected)
                    if method == "definition":
                        self.assertEqual(expected[0]["range"]["start"]["line"], 2 if moved else 1)
                    self.assertEqual(server.handle(request), expected)

    def test_first_references_rechecks_importer_if_a_name_moves_within_its_header(self):
        self.worker.write_text('import "core:bytes"\n' + self.worker.read_text())
        server, fresh = Server(io.BytesIO(), stores=2), Server(io.BytesIO(), stores=0)
        # Same signature, but the unchanged prefix now ends before the name.
        edited = self.worker.read_text().replace("fn value", "fn  value")
        for instance in (server, fresh):
            self.open(instance, self.main)
            self.open(instance, self.worker)
            instance.handle({"method": "textDocument/didChange", "params": {
                "textDocument": {"uri": self.worker.as_uri()}, "contentChanges": [{"text": edited}]}})
        main = server.stores.held[str(self.main)][0]
        self.assertIsNotNone(main.prior_entry)
        checked = []
        original = IndexStore._recheck

        def observe(index, store, path, *args):
            checked.append(path)
            return original(index, store, path, *args)

        expected = self.query(fresh, "references")
        with patch.object(IndexStore, "_recheck", observe):
            self.assertEqual(self.query(server, "references"), expected)
        self.assertEqual(checked, [self.main])
        self.assertIsNone(main.prior_entry)
        self.assertFalse(server.analyses.unfinished(str(self.main)).whole)
        definition = self.query(fresh, "definition")
        self.assertEqual(definition[0]["range"]["start"]["character"], 8)
        self.assertEqual(self.query(server, "definition"), definition)

    def test_first_references_after_edit_reuses_unchanged_dependencies(self):
        self.worker.write_text('import "core:bytes"\n' + self.worker.read_text())
        server, fresh = Server(io.BytesIO(), stores=2), Server(io.BytesIO(), stores=0)
        for instance in (server, fresh):
            self.open(instance, self.main)
            self.open(instance, self.worker)
            for value in ("8", "9"):
                instance.handle({"method": "textDocument/didChange", "params": {
                    "textDocument": {"uri": self.worker.as_uri()},
                    "contentChanges": [{"text": self.worker.read_text().replace("7", value)}]}})
        self.assertEqual(server.published, fresh.published)
        worker = server.stores.held[str(self.worker)][0]
        self.assertIsNone(worker.index)
        self.assertIsNone(server.stores.held[str(self.main)][0].prior_entry)
        self.assertGreater(len(worker.modules), 1)
        checked = []
        original = IndexStore._recheck

        def observe(index, store, path, *args):
            if store is worker: checked.append(path.name)
            return original(index, store, path, *args)

        expected = self.query(fresh, "references")
        self.assertEqual(len(expected), 2)
        with patch.object(IndexStore, "_recheck", observe):
            self.assertEqual(self.query(server, "references"), expected)
        self.assertEqual(checked, [self.worker.name])
        self.assertEqual(self.query(server, "definition"), self.query(fresh, "definition"))

    def test_first_references_after_edit_rechecks_moved_dependency(self):
        helper = self.worker.with_name("helper.crk")
        helper.write_text("pub fn amount() -> i32 { return 7 }\n")
        self.worker.write_text('import "project:helper"\npub fn value() -> i32 { return helper.amount() }\n')
        server, fresh = Server(io.BytesIO(), stores=2), Server(io.BytesIO(), stores=0)
        self.open(server, self.main)
        self.open(server, self.worker)
        helper.write_text("// moved\n" + helper.read_text())
        edited = self.worker.read_text().replace("amount()", "amount() + 1")
        server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": {"uri": self.worker.as_uri()}, "contentChanges": [{"text": edited}]}})
        self.open(fresh, self.main)
        self.open(fresh, self.worker, edited)
        self.assertEqual(self.query(server, "references"), self.query(fresh, "references"))
        main = server.stores.held[str(self.main)][0]
        worker = server.stores.held[str(self.worker)][0]
        self.assertIsNot(main.index.sound[str(helper)].part, worker.index.sound[str(helper)].part)
        params = {"textDocument": {"uri": self.worker.as_uri()}, "position": {"line": 1, "character": 39}}
        expected = fresh.definition(params)
        self.assertEqual(expected[0]["range"]["start"]["line"], 1)
        self.assertEqual(server.definition(params), expected)

    def test_cancelled_dependency_opening_never_publishes_unjoined_parts(self):
        self.worker.write_text('import "core:bytes"\n' + self.worker.read_text())
        server, fresh = Server(io.BytesIO(), stores=2), Server(io.BytesIO(), stores=0)
        for instance in (server, fresh):
            self.open(instance, self.main)
            self.open(instance, self.worker)
        # Let main finish indexing while the new entry still waits.
        server.analyses[str(self.main)]
        later = server.analyses.unfinished(str(self.worker))
        worker = later.store
        self.assertIsNone(worker.index)
        donor = server.stores.held[str(self.main)][0].index
        original = dict(donor.sound)
        borrowed = []
        borrow = IndexStore.borrow_opening

        def observe(index, *args):
            borrowed.append(index)
            return borrow(index, *args)

        server.superseded = lambda: bool(borrowed and borrowed[0].sound)
        with patch.object(IndexStore, "borrow_opening", observe), self.assertRaises(Superseded):
            later.analysis()
        self.assertTrue(borrowed[0].sound)
        self.assertIsNone(worker.index)
        self.assertIsNone(later.made)
        self.assertFalse(worker.captured)
        self.assertEqual(donor.sound, original)
        server.superseded = None
        self.assertEqual(self.query(server, "references"), self.query(fresh, "references"))
        self.assertFalse(later.whole)
        self.assertIsNot(worker.index, borrowed[0])

    def test_opening_an_import_with_failing_entry_tests_uses_ordinary_diagnostics(self):
        self.worker.write_text('import "core:bytes"\n' + self.worker.read_text() + 'test "entry" { missing() }\n')
        server, fresh = Server(io.BytesIO(), stores=2), Server(io.BytesIO(), stores=0)
        for instance in (server, fresh):
            self.open(instance, self.main)
            self.open(instance, self.worker)
        self.assertTrue(fresh.published[str(self.worker)][str(self.worker)])
        self.assertEqual(server.published, fresh.published)
        self.assertIn(str(self.main), server.stores.held)
        self.assertNotIn(str(self.worker), server.stores.held)

    def test_same_cursor_edit_retargets_before_first_navigation(self):
        self.worker.write_text(self.worker.read_text() + "pub fn other() -> i32 { return 9 }\n")
        for server in (self.server, self.control):
            self.open(server, self.main)
        store = self.server.stores.held[str(self.main)][0]
        self.assertIsNotNone(store.opening)
        for server in (self.server, self.control):
            server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": {"uri": self.main.as_uri()},
                "contentChanges": [{"text": self.main.read_text().replace("value", "other")}]}})
        self.assertIsNone(store.opening)
        self.assertFalse(store.captured)
        definition = self.query(self.server, "definition")
        self.assertEqual(definition, self.query(self.control, "definition"))
        self.assertEqual(definition[0]["range"]["start"]["line"], 1)
        self.assertEqual(self.query(self.server, "references"), self.query(self.control, "references"))

    def test_transitive_overlay_before_references_drops_only_affected_parts(self):
        helper = self.main.with_name("helper.crk")
        helper.write_text("pub fn amount() -> i32 { return 7 }\n")
        self.worker.write_text('import "project:helper"\npub fn value() -> i32 { return helper.amount() }\n')
        for server in (self.server, self.control):
            self.open(server, self.main)
        store = self.server.stores.held[str(self.main)][0]
        self.assertTrue({helper, self.worker, self.main} <= store.opening_parts.keys())
        # Moving the helper leaves the worker's text and interface intact.
        # Its checked spans still refer to the old declaration.
        for server in (self.server, self.control):
            self.open(server, helper, "// moved\n" + helper.read_text())
        self.assertTrue(store.opening_parts)
        self.assertTrue({helper, self.worker, self.main}.isdisjoint(store.opening_parts))
        params = {"textDocument": {"uri": helper.as_uri()}, "position": {"line": 1, "character": 9}}
        expected = self.control.references(params)
        self.assertIn(self.worker.as_uri(), {location["uri"] for location in expected})
        self.assertEqual(self.server.references(params), expected)
        self.assertFalse(store.opening_parts)

    def test_reuse_dependency_capture_then_recheck_changed_helpers(self):
        self.worker.write_text(self.worker.read_text() + 'pub error Failure { Missing = "missing" }\n')
        base = self.main.read_text() + 'error Error { Empty = "empty" }\n'
        source = base + "fn show() { print(error_message(Error.Empty)) }\n"
        self.open(self.server, self.main, source)
        store = self.server.stores.held[str(self.main)][0]
        self.assertIn(self.main, store.opening_parts)
        self.assertIn(self.worker, store.opening_parts)
        for helper in ("error_message", "error_name", None):
            text = source.replace("error_message", helper) if helper else base
            if text != source:
                self.server.handle({"method": "textDocument/didChange", "params": {
                    "textDocument": {"uri": self.main.as_uri()}, "contentChanges": [{"text": text}]}})
            fresh = Server(io.BytesIO(), stores=0)
            self.open(fresh, self.main, text)
            self.assertEqual(self.server.published, fresh.published)
            for method in ("definition", "references"):
                expected = self.query(fresh, method)
                self.assertTrue(expected)
                self.assertEqual(self.query(self.server, method), expected)
            self.assertEqual(store.index.texts, {helper} if helper else set())

    def test_references_first_adds_only_missing_enum_headers_and_tracks_a_move(self):
        self.worker.write_text(self.worker.read_text()
                               + 'pub error Failure { Missing = "missing", Gone = "gone" }\n'
                               + 'fn describe() { print(error_message(Failure.Missing)) }\n')
        self.main.write_text(self.main.read_text()
                             + 'type Box(comptime T: Type) { x: T }\n'
                             + 'fn show() { print(error_name(worker.Failure.Gone)) }\n')
        fresh = Server(io.BytesIO(), stores=0)
        for server in (self.server, fresh):
            self.open(server, self.main)
        store = self.server.stores.held[str(self.main)][0]
        with patch.object(IndexStore, "_recheck", side_effect=AssertionError) as checked:
            self.assertEqual(self.query(self.server, "references"), self.query(fresh, "references"))
        checked.assert_not_called()
        self.assertFalse(self.server.analyses.unfinished(str(self.main)).whole)
        worker = store.index.sound[str(self.worker)]
        for declarations in worker.own.nodes:
            helpers = [node for node in declarations if node.attrs.get("error_text")]
            self.assertEqual(len(helpers), 2)
            self.assertEqual(len({node.value for node in helpers}), 2)
        params = {"textDocument": {"uri": self.main.as_uri()}, "position": {"line": 4, "character": 38}}
        for moved in (False, True):
            if moved:
                for server in (self.server, fresh):
                    self.open(server, self.worker, "// moved\n" + self.worker.read_text())
            definition = fresh.definition(params)
            self.assertEqual(definition[0]["range"]["start"]["line"], 1 + moved)
            self.assertEqual(self.server.definition(params), definition)
            self.assertEqual(self.server.references(params), fresh.references(params))

    def test_generated_parameter_with_a_source_span_requires_a_real_check(self):
        self.worker.write_text(self.worker.read_text() + 'pub error Failure { Missing = "missing" } // e\n')
        self.main.write_text(self.main.read_text() + 'fn show() { print(error_name(worker.Failure.Missing)) }\n')
        fresh = Server(io.BytesIO(), stores=0)
        for server in (self.server, fresh):
            self.open(server, self.main)
        checked, original = [], IndexStore._recheck

        def record(index, owner, path, *args):
            checked.append(path)
            return original(index, owner, path, *args)

        with patch.object(IndexStore, "_recheck", record):
            self.assertEqual(self.query(self.server, "references"), self.query(fresh, "references"))
        self.assertIn(self.worker, checked)

    def test_opening_missing_a_program_wide_error_helper_rechecks_entry(self):
        self.main.write_text(self.main.read_text() + 'error Error { Empty = "empty" }\n')
        self.worker.write_text(self.worker.read_text() + 'error Failure { Missing = "missing" }\n'
                               'fn message() { print(error_message(Failure.Missing)) }\n')
        for server in (self.server, self.control):
            self.open(server, self.main)
        store = self.server.stores.held[str(self.main)][0]
        self.assertIsNotNone(store.opening)
        checked, original = [], IndexStore._recheck

        def record(index, owner, path, *args):
            if owner is store: checked.append(path)
            return original(index, owner, path, *args)

        with patch.object(IndexStore, "_recheck", record):
            for method in ("definition", "references"):
                expected = self.query(self.control, method)
                self.assertTrue(expected)
                self.assertEqual(self.query(self.server, method), expected)
        self.assertIn(self.main, checked)
        self.assertIsNone(store.opening)
        self.assertFalse(store.captured)

    def test_lock_change_before_first_navigation_drops_opening_until_repaired(self):
        library = self.main.parent / "lib"
        library.mkdir()
        self.worker.rename(library / self.worker.name)
        self.main.write_text(self.main.read_text().replace("project:worker", "ext:worker"))
        self.config.write_text('[collections]\next = "lib"\n')
        self.assertEqual(lock_command(self.main.parent, out=lambda _: None), 0)
        lock = self.main.with_name("crank.lock")
        original = lock.read_bytes()
        for server in (self.server, self.control):
            self.open(server, self.main)
        store = self.server.stores.held[str(self.main)][0]
        self.assertIsNotNone(store.opening)
        for data, valid in ((b"lock = 0\n", False), (original, True)):
            lock.write_bytes(data)
            for server in (self.server, self.control):
                server.handle({"method": "workspace/didChangeWatchedFiles", "params": {
                    "changes": [{"uri": lock.as_uri(), "type": 2}]}})
            self.assertIsNone(store.opening)
            self.assertFalse(store.opening_parts)
            self.assertEqual(self.server.published, self.control.published)
            for method in ("definition", "references"):
                expected = self.query(self.control, method)
                self.assertEqual(bool(expected), valid)
                self.assertEqual(self.query(self.server, method), expected)

    def test_navigation_then_private_edit_rechecks_pinned_bytes_before_reuse(self):
        library = self.main.parent / "lib"
        library.mkdir()
        helper = library / "helper.crk"
        original = b"pub fn amount() -> i32 { return 7 }\n"
        helper.write_bytes(original)
        self.worker.write_text('import "ext:helper"\npub fn value() -> i32 { return helper.amount() }\n')
        self.config.write_text('[collections]\next = "lib"\n')
        self.assertEqual(lock_command(self.main.parent, out=lambda _: None), 0)
        warm, ordinary = Server(io.BytesIO(), stores=2), Server(io.BytesIO(), stores=0)
        for server in (warm, ordinary):
            self.open(server, self.main)
            self.open(server, self.worker)
            self.assertTrue(self.query(server, "references"))
        self.assertFalse(warm.reference_stores.held)
        self.assertIn(str(self.main), warm.stores.held)
        # Disk text is still identical after universal newline decoding.
        for data, valid in ((original.replace(b"\n", b"\r\n"), False), (original, True)):
            helper.write_bytes(data)
            text = self.worker.read_text().replace("amount()", "amount() + 1") if not valid else self.worker.read_text()
            for server in (warm, ordinary):
                server.handle({"method": "textDocument/didChange", "params": {
                    "textDocument": {"uri": self.worker.as_uri()}, "contentChanges": [{"text": text}]}})
            self.assertEqual(warm.published, ordinary.published)
            self.assertEqual(any(group for files in warm.published.values() for group in files.values()), not valid)
            for method in ("definition", "references"):
                self.assertEqual(self.query(warm, method), self.query(ordinary, method))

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

    def test_cancel_during_generated_helper_lookup_drops_partial_join_and_retries(self):
        self.worker.write_text(self.worker.read_text() + 'pub error Failure { Missing = "missing" }\n')
        self.main.write_text(self.main.read_text() + 'fn show() { print(error_name(worker.Failure.Missing)) }\n')
        self.open(self.server, self.main)
        later = self.server.analyses.unfinished(str(self.main))
        store = later.store
        sink = store.opening_parts[self.worker][1][0]
        self.assertIsNone(sink.stop)
        original = sink.site
        cancelled = False

        def cancel_at_parameter(token, name):
            nonlocal cancelled
            if name == "e": cancelled = True
            return original(token, name)

        self.server.superseded = lambda: cancelled
        with patch.object(sink, "site", cancel_at_parameter), self.assertRaises(Superseded):
            self.query(self.server, "references")
        self.assertTrue(cancelled)
        self.assertIsNone(sink.stop)
        self.assertIsNone(later.made)
        self.assertFalse(store.index.sound)
        self.assertFalse(store.captured)
        self.server.superseded = None
        self.open(self.control, self.main)
        self.assertEqual(self.query(self.server, "references"), self.query(self.control, "references"))

    def test_repeat_definition_uses_current_request_during_target_lookup(self):
        self.open(self.server, self.main)
        answer = self.query(self.server, "definition")
        store = self.server.stores.held[str(self.main)][0]
        sink = store.captured[self.main][0]
        self.assertIsNone(sink.stop)
        original = sink.site
        cancelled = False

        def cancel_at_target(token, name):
            nonlocal cancelled
            cancelled = True
            return original(token, name)

        self.server.superseded = lambda: cancelled
        with patch.object(sink, "site", cancel_at_target), self.assertRaises(Superseded):
            self.query(self.server, "definition")
        self.assertIsNone(sink.stop)
        self.assertFalse(store.captured)
        self.server.superseded = None
        self.assertEqual(self.query(self.server, "definition"), answer)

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
