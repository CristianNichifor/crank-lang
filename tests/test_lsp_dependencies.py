"""Incremental editor responses must agree with a newly opened workspace."""
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from crank_lang.frontend.lockfile import lock_command
from crank_lang.tooling.lsp_server import Server, read_message, uri_from_path


class EditorDependencies(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.leaf = self.root / "leaf.crk"
        self.middle = self.root / "middle.crk"
        self.main = self.root / "main.crk"
        self.other = self.root / "other.crk"
        self.leaf.write_text("pub fn value() -> i32 { return 7 }\n")
        self.middle.write_text("import leaf.{value}\npub fn result() -> i32 { return value() }\n")
        self.main.write_text("import middle.{result}\nfn main() { print(result()) }\n")
        self.other.write_text("fn unrelated() {}\n")
        self.server = Server(io.BytesIO())

    def notify(self, file, event="didOpen", text=None):
        params = {"textDocument": {"uri": uri_from_path(file)}}
        if event == "didOpen":
            params["textDocument"]["text"] = file.read_text() if text is None else text
        elif event == "didChange":
            params["contentChanges"] = [{"text": text}]
        self.server.handle({"method": "textDocument/" + event, "params": params})

    def watch(self, *changes):
        self.server.handle({"method": "workspace/didChangeWatchedFiles", "params": {
            "changes": [{"uri": uri_from_path(file), "type": kind} for file, kind in changes]}})

    def compare_fresh(self, error):
        entry = str(self.main)
        current = self.server.analyses[entry]
        fresh = Server(io.BytesIO())
        fresh.documents.update(self.server.documents)
        expected = fresh.analyse(entry)

        def diagnostics(analysis):
            return [(file, item.code, item.message, item.token.line, item.token.col)
                    for file, items in analysis.grouped.items() for item in items]

        self.assertEqual(bool(diagnostics(expected)), error)
        self.assertEqual(diagnostics(current), diagnostics(expected))
        self.assertEqual(current.sources, expected.sources)
        self.assertEqual(current.index.occurrences, expected.index.occurrences)

    def test_transitive_overlay_edit_and_close_refresh_only_dependents(self):
        self.notify(self.main)
        self.notify(self.other)
        unrelated = self.server.analyses[str(self.other)]
        self.notify(self.leaf, text="pub fn value() -> bool { return true }\n")
        self.compare_fresh(True)
        self.notify(self.leaf, "didChange", "pub fn value(\n")
        self.compare_fresh(True)
        self.assertNotIn(str(self.main), self.server.last_good)
        self.notify(self.leaf, "didClose")
        self.compare_fresh(False)
        self.assertIs(self.server.analyses[str(self.other)], unrelated)

    def test_cold_stores_share_the_edited_buffer_preflight(self):
        for file in (self.main, self.middle, self.leaf):
            self.notify(file)
        self.assertEqual(self.server.stores.held, {})

        source = self.leaf.read_text()
        definition = {"method": "textDocument/definition", "params": {
            "textDocument": {"uri": uri_from_path(self.middle)},
            "position": {"line": 0, "character": 14}}}

        def compare_definition():
            fresh = Server(io.BytesIO(), stores=0)
            fresh.documents.update(self.server.documents)
            expected = fresh.handle(definition)
            self.assertTrue(expected)
            self.assertEqual(self.server.handle(definition), expected)
            self.assertTrue(all(not diagnostics for entry in self.server.published.values()
                                for diagnostics in entry.values()))

        with patch.object(self.server, "_parses", wraps=self.server._parses) as preflight:
            self.notify(self.leaf, "didChange", "pub fn value(\n")
            preflight.assert_called_once_with(str(self.leaf))
            self.assertEqual(self.server.stores.held, {})
            self.compare_fresh(True)
            preflight.reset_mock()

            self.notify(self.leaf, "didChange", "\n" + source)
            preflight.assert_called_once_with(str(self.leaf))
            self.assertEqual(set(self.server.stores.held), {str(self.main), str(self.middle), str(self.leaf)})
            compare_definition()
            preflight.reset_mock()

            self.notify(self.leaf, "didChange", source)
            preflight.assert_not_called()
            compare_definition()

    def test_full_buffer_import_edits_publish_current_diagnostics_and_related_ranges(self):
        self.server.related_information = True
        main, middle, leaf = map(uri_from_path, (self.main, self.middle, self.leaf))
        visible = {}

        def receive():
            self.server.output.seek(0)
            for message in iter(lambda: read_message(self.server.output), None):
                params = message["params"]
                visible[params["uri"]] = params["diagnostics"]
            self.server.output.seek(0)
            self.server.output.truncate()

            whole = Server(io.BytesIO(), stores=0)
            whole.related_information = True
            for path, text in self.server.documents.items():
                whole.handle({"method": "textDocument/didOpen", "params": {
                    "textDocument": {"uri": uri_from_path(path), "text": text}}})
            whole.output.seek(0)
            expected = {}
            for message in iter(lambda: read_message(whole.output), None):
                params = message["params"]
                expected[params["uri"]] = params["diagnostics"]
            self.assertEqual({uri: items for uri, items in visible.items() if items},
                             {uri: items for uri, items in expected.items() if items})

        self.notify(self.main)
        self.notify(self.leaf)
        source = ("fn helper() -> i32 { return 7 }\n"
                  "pub fn value() -> i32 { return helper() }\n")
        for text in (source, source.replace("return 7", "return 8")):
            self.notify(self.leaf, "didChange", text)
            receive()
            self.assertEqual(visible[main], [])
            self.assertEqual(visible[leaf], [])

        self.notify(self.leaf, "didChange", "pub fn value() -> bool { return true }\n")
        receive()
        issue, = visible[middle]
        self.assertEqual(issue["code"], "E103")

        self.notify(self.leaf, "didChange", "pub fn value(\n")
        receive()
        issue, = visible[leaf]
        self.assertEqual(issue["code"], "E002")
        self.assertEqual(visible[middle], [])

        imports = 'import "base:mem" as memory\nimport "core:option" as options\n'
        shadowed = imports + source.replace("return 7", "let memory = 7 let options = 8 return memory")
        for leading in ("", "// 😀\r\n\r\n"):
            self.notify(self.leaf, "didChange", leading + shadowed)
            receive()
            start = leading.count("\n")
            self.assertEqual([issue["code"] for issue in visible[leaf]], ["E293", "E293"])
            for index, (issue, name) in enumerate(zip(visible[leaf], ("memory", "options"))):
                note, = issue["relatedInformation"]
                self.assertEqual(note, {
                    "location": {"uri": leaf, "range": {
                        "start": {"line": start + index, "character": 0},
                        "end": {"line": start + index, "character": 6}}},
                    "message": f"{name} is imported here",
                })

        self.notify(self.leaf, "didChange", source)
        receive()
        self.assertEqual(visible[leaf], [])
        self.notify(self.leaf, "didChange", shadowed)
        receive()
        self.notify(self.leaf, "didClose")
        receive()
        self.assertEqual(visible[leaf], [])

    def test_open_new_unsaved_module_refreshes_missing_import(self):
        source = self.leaf.read_text()
        self.leaf.unlink()
        self.notify(self.main)
        self.compare_fresh(True)
        self.notify(self.leaf, text=source)
        self.compare_fresh(False)
        self.assertFalse(self.leaf.exists())
        self.notify(self.leaf, "didClose")
        self.compare_fresh(True)

    def test_watcher_batches_and_import_creation(self):
        self.notify(self.main)
        self.notify(self.other)
        self.leaf.write_text("pub fn value() -> bool { return true }\n")
        with patch.object(self.server, "analyse", wraps=self.server.analyse) as analyse:
            self.watch((self.middle, 2), (self.leaf, 2))
            analyse.assert_called_once_with(str(self.main))
        self.compare_fresh(True)
        self.leaf.unlink()
        self.watch((self.leaf, 3))
        self.compare_fresh(True)
        self.leaf.write_text("pub fn value() -> i32 { return 8 }\n")
        self.watch((self.leaf, 1))
        self.compare_fresh(False)

    def test_navigation_tracks_moved_import_declaration_through_repair_and_close(self):
        leaf_uri, importer_uri = map(uri_from_path, (self.leaf, self.middle))
        leaf_text = self.leaf.read_text()
        importer_text = self.middle.read_text()

        def value_at(uri, line, column):
            return {"uri": uri, "range": {
                "start": {"line": line, "character": column},
                "end": {"line": line, "character": column + len("value")},
            }}

        def check(declaration_line, importer_shift=0):
            fresh = Server(io.BytesIO(), stores=0)
            for path, text in self.server.documents.items():
                fresh.handle({"method": "textDocument/didOpen", "params": {
                    "textDocument": {"uri": uri_from_path(path), "text": text}}})
            import_line, call_line = importer_text.splitlines()
            imported = value_at(importer_uri, importer_shift, import_line.index("value"))
            called = value_at(importer_uri, importer_shift + 1, call_line.index("value"))
            declaration = (None if declaration_line is None
                           else value_at(leaf_uri, declaration_line, leaf_text.index("value")))
            sites = (imported, called)
            if str(self.leaf) in self.server.documents and declaration is not None:
                sites += (declaration,)
            for site in sites:
                params = {"textDocument": {"uri": site["uri"]}, "position": site["range"]["start"]}
                for method, expected in (
                        ("definition", None if declaration is None else [declaration]),
                        ("references", None if declaration is None else [declaration, imported, called])):
                    with self.subTest(method=method, site=site, declaration_line=declaration_line):
                        request = {"method": f"textDocument/{method}", "params": params}
                        self.assertEqual(fresh.handle(request), expected)
                        self.assertEqual(self.server.handle(request), expected)

        self.notify(self.middle)
        self.notify(self.leaf)
        check(0)
        self.notify(self.leaf, "didChange", "// Move the declaration\n\n" + leaf_text)
        check(2)
        self.notify(self.leaf, "didChange", "\n\npub fn value(\n")
        check(None)
        self.notify(self.middle, "didChange", "\n" + importer_text)
        check(None, importer_shift=1)
        self.notify(self.leaf, "didChange", "\n\n\n" + leaf_text)
        check(3, importer_shift=1)
        self.notify(self.leaf, "didClose")
        check(0, importer_shift=1)

    def test_scans_validate_other_dependencies_even_without_a_watcher(self):
        self.main.write_text("import middle.{result}\nimport leaf.{value}\nfn main() { print(value(), result()) }\n")
        self.notify(self.leaf)
        use = {"textDocument": {"uri": uri_from_path(self.leaf)}, "position": {"line": 0, "character": 9}}

        def check(includes_main):
            fresh = Server(io.BytesIO())
            fresh.documents.update(self.server.documents)
            expected = fresh.references(use)
            self.assertEqual(uri_from_path(self.main) in {ref["uri"] for ref in expected}, includes_main)
            self.assertEqual(self.server.references(use), expected)

        check(True)
        cached = self.server.scanned[str(self.main)]
        check(True)
        self.assertIs(cached, self.server.scanned[str(self.main)])
        text = self.middle.read_text()
        self.middle.write_text("pub fn result(\n")
        check(False)
        self.middle.write_text(text)
        check(True)

    def test_scans_validate_collection_roots_without_a_watcher(self):
        for name in ("original", "alternate", "client"):
            (self.root / name).mkdir()
        original = self.root / "original" / "values.crk"
        alternate = self.root / "alternate" / "values.crk"
        for module in (original, alternate):
            # Pin the exact LF bytes sent by notify(), including on Windows.
            module.write_bytes(self.leaf.read_text().encode("utf-8"))
        importer = self.root / "client" / "use.crk"
        importer.write_text('import "lib:values"\nfn main() { print(values.value()) }\n')
        config = importer.with_name("crank.toml")
        workspace = {"rootUri": uri_from_path(self.root)}
        self.server.initialize(workspace)
        self.notify(original)
        self.notify(alternate)

        def compare(module, includes_importer):
            fresh = Server(io.BytesIO())
            fresh.initialize(workspace)
            fresh.documents.update(self.server.documents)
            params = {"textDocument": {"uri": uri_from_path(module)}, "position": {"line": 0, "character": 9}}
            rename = {**params, "newName": "number"}
            if includes_importer:
                # The hypothetical rename changes the bytes of a pinned module.
                for server in (fresh, self.server):
                    with self.assertRaisesRegex(ValueError, "introduces checker errors"):
                        server.rename(rename)
            else:
                edits = self.server.rename(rename)
                self.assertEqual(edits, fresh.rename(rename))
                self.assertEqual(set(edits["changes"]), {uri_from_path(module)})
            expected = fresh.references(params)
            self.assertEqual(uri_from_path(importer) in {ref["uri"] for ref in expected}, includes_importer)
            self.assertEqual(self.server.references(params), expected)

        for root in ("original", "alternate", "original"):
            config.write_text(f'[collections]\nlib = "../{root}"\n')
            self.assertEqual(lock_command(config.parent, out=lambda _: None), 0)
            compare(original, root == "original")
            compare(alternate, root == "alternate")
            cached = self.server.scanned[str(importer)]
            compare(original, root == "original")
            self.assertIs(self.server.scanned[str(importer)], cached)

    def test_broken_open_importer_does_not_contribute_stale_rename_edits(self):
        self.notify(self.leaf)
        self.notify(self.middle)
        use = {"textDocument": {"uri": uri_from_path(self.leaf)}, "position": {"line": 0, "character": 9}}
        self.assertIn(uri_from_path(self.middle), self.server.rename({**use, "newName": "number"})["changes"])
        self.notify(self.middle, "didChange", "fn unfinished(\n")
        self.assertIn(str(self.middle), self.server.last_good)  # available for signature help
        self.assertEqual({ref["uri"] for ref in self.server.references(use)}, {uri_from_path(self.leaf)})
        self.assertEqual(set(self.server.rename({**use, "newName": "number"})["changes"]), {uri_from_path(self.leaf)})

    def test_open_overlay_wins_over_disk_notification_until_close(self):
        self.notify(self.main)
        self.notify(self.leaf)
        self.leaf.write_text("pub fn value() -> bool { return false }\n")
        with patch.object(self.server, "analyse", wraps=self.server.analyse) as analyse:
            self.watch((self.leaf, 2))
            analyse.assert_not_called()
        self.compare_fresh(False)
        self.notify(self.leaf, "didClose")
        self.compare_fresh(True)

    def test_shared_import_diagnostics_survive_until_last_importer_drops_them(self):
        self.leaf.write_text("pub fn value() -> bool { return true }\n")
        visible = {}
        target = uri_from_path(self.middle)

        def receive(message):
            params = message["params"]
            visible[params["uri"]] = params["diagnostics"]

        with patch.object(self.server, "send", side_effect=receive):
            self.notify(self.main)
            issue, = visible[target]
            self.notify(self.other, text=self.main.read_text())
            self.assertEqual(visible[target], [issue])
            self.notify(self.main, "didChange", "fn main() {}\n")
            self.assertEqual(visible[target], [issue])
            self.notify(self.main, "didChange", self.main.read_text())
            self.notify(self.other, "didClose")
            self.assertEqual(visible[target], [issue])
            self.notify(self.main, "didClose")
            self.assertEqual(visible[target], [])
