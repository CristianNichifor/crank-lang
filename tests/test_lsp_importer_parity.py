"""Cross-document navigation with one unopened qualified importer."""
import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.lsp_server import Server


DECLARATION = "module worker\n\npub fn value() -> i32 { return 7 }\n"
MAIN = 'import "project:worker"\nfn main() { print(worker.value()) }\n'
CHECKS = ('import "project:worker"\n'
          'fn extra() -> i32 { return worker.value() }\n')


def spans(text):
    """Expected UTF-16 ranges, independently of the server's line index."""
    for line, source in enumerate(text.splitlines()):
        if "value" in source:
            start = len(source.split("value", 1)[0].encode("utf-16-le")) // 2
            yield {"start": {"line": line, "character": start},
                   "end": {"line": line, "character": start + len("value")}}


class ImporterParityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.main = self.root / "main.crk"
        self.worker = self.root / "worker.crk"
        self.checks = self.root / "checks.crk"
        for path, text in ((self.main, MAIN), (self.worker, DECLARATION), (self.checks, CHECKS)):
            path.write_bytes(text.encode())
        self.overlays = {self.main: MAIN, self.worker: DECLARATION}
        self.warm = self.start(stores=1)

    @staticmethod
    def notify(server, method, file, text=None):
        params = {"textDocument": {"uri": file.as_uri()}}
        if method == "didOpen": params["textDocument"]["text"] = text
        if method == "didChange": params["contentChanges"] = [{"text": text}]
        server.handle({"method": "textDocument/" + method, "params": params})

    def start(self, stores):
        server = Server(io.BytesIO(), stores=stores)
        server.handle({"method": "initialize", "params": {"rootUri": self.root.as_uri()}})
        for file, text in self.overlays.items():
            self.notify(server, "didOpen", file, text)
        return server

    def change(self, file, text):
        self.overlays[file] = text
        self.notify(self.warm, "didChange", file, text)

    def verify(self, *, importer=CHECKS, rename=False, initial=False):
        # A new server never sees any earlier file version or reference store.
        fresh = self.start(stores=0)
        expected = {self.main: list(spans(self.overlays[self.main])),
                    self.worker: list(spans(self.overlays[self.worker]))}
        if importer is not None: expected[self.checks] = list(spans(importer))
        locations = [{"uri": path.as_uri(), "range": span} for path in sorted(expected)
                     for span in expected[path]]
        params = {"textDocument": {"uri": self.main.as_uri()}, "position": expected[self.main][0]["start"]}

        def compare(method, answer, **extra):
            request = {"method": "textDocument/" + method, "params": {**params, **extra}}
            self.assertEqual(fresh.handle(request), answer, method)
            self.assertEqual(self.warm.handle(request), answer, method)

        compare("definition", [{"uri": self.worker.as_uri(), "range": expected[self.worker][0]}])
        compare("references", locations)
        if initial: self.assertIn(str(self.checks), self.warm.reference_stores.held)
        compare("references", [item for item in locations if item["uri"] != self.worker.as_uri()],
                context={"includeDeclaration": False})
        if rename:
            edits = {file.as_uri(): [{"range": span, "newText": "read_value"} for span in ranges]
                     for file, ranges in expected.items()}
            compare("rename", {"changes": edits}, newName="read_value")
        self.assertEqual(set(self.warm.documents), set(map(str, self.overlays)))
        if self.checks not in self.overlays:
            self.assertNotIn(str(self.checks), self.warm.published)

    def test_disk_changes_and_repair_under_an_unsaved_declaration(self):
        self.verify(initial=True)
        self.change(self.worker, DECLARATION.replace("pub fn", "// moved\n\npub fn"))
        edited = CHECKS.replace("return", 'print("😀") return') + "fn second() -> i32 { return worker.value() }\n"
        self.checks.write_bytes(edited.replace("\n", "\r\n").encode())
        self.verify(importer=edited)
        # No watcher message. A previous valid body must not leak into a
        # workspace rename while the closed importer cannot be parsed.
        self.checks.write_bytes(b'import "project:worker"\nfn broken( // worker.value()\n')
        self.verify(importer=None, rename=True)
        self.checks.write_bytes(edited.encode())
        self.verify(importer=edited, rename=True)
        self.change(self.worker, DECLARATION)
        self.checks.write_bytes(CHECKS.encode())
        self.verify(rename=True)

    def test_open_overlay_replaces_disk_importer_and_close_restores_disk(self):
        # Same module spelling and function in another project inside the
        # workspace. Its calls and declaration must never be renamed here.
        nested = self.root / "nested"
        nested.mkdir()
        (nested / "crank.toml").write_bytes(b"")
        (nested / "worker.crk").write_bytes(DECLARATION.encode())
        (nested / "checks.crk").write_bytes(CHECKS.encode())
        self.verify(initial=True)
        overlay = CHECKS.replace("worker.value()", "0")
        self.overlays[self.checks] = overlay
        self.notify(self.warm, "didOpen", self.checks, overlay)
        self.assertNotIn(str(self.checks), self.warm.reference_stores.held)
        self.verify(importer=None, rename=True)
        restored = "\n\n" + CHECKS
        self.change(self.checks, restored)
        self.verify(importer=restored, rename=True)
        self.overlays.pop(self.checks)
        self.notify(self.warm, "didClose", self.checks)
        self.assertFalse(self.warm.reference_stores.held)
        self.verify(rename=True)
