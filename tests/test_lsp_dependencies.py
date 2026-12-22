"""Incremental editor responses must agree with a newly opened workspace."""
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Server, uri_from_path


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
