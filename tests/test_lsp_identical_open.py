"""Opening an already imported file must preserve navigation and refresh its readers."""
import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.lsp_server import Server, read_message


class IdenticalOpenTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.reader = self.root / "reader.crk"
        self.library = self.root / "library.crk"
        self.other = self.root / "other.crk"
        self.checks = self.root / "checks.crk"
        self.declaration = "pub fn transform() -> i32 { return 7 }\n"
        self.reader_text = "import library.{transform}\nfn answer() -> i32 { return transform() }\n"
        self.checks_text = 'import library.{transform}\ntest "result" { assert_equal(transform(), 7) }\n'
        for file, text in ((self.reader, self.reader_text), (self.library, self.declaration),
                           (self.other, self.declaration), (self.checks, self.checks_text)):
            file.write_text(text, encoding="utf-8")
        (self.root / "unrelated.crk").write_text("fn local(transform: i32) -> i32 { return transform }\n", encoding="utf-8")
        self.overlays = {}
        self.visible = {}
        self.warm = self.start(Server(io.BytesIO()))

    def start(self, server):
        server.handle({"method": "initialize", "params": {"rootUri": self.root.as_uri()}})
        server.related_information = True
        return server

    @staticmethod
    def notify(server, method, file, text):
        params = {"textDocument": {"uri": file.as_uri()}}
        if method == "didOpen": params["textDocument"]["text"] = text
        if method == "didChange": params["contentChanges"] = [{"text": text}]
        server.handle({"method": "textDocument/" + method, "params": params})

    @staticmethod
    def diagnostics(server, visible):
        server.output.seek(0)
        for message in iter(lambda: read_message(server.output), None):
            if message["method"] == "textDocument/publishDiagnostics":
                params = message["params"]
                visible[params["uri"]] = params["diagnostics"]
        server.output.seek(0)
        server.output.truncate()
        return {key: items for key, items in visible.items() if items}

    def update(self, method, file, text=None):
        if method == "didClose":
            del self.overlays[file]
        else:
            if text is None: text = file.read_text(encoding="utf-8")
            self.overlays[file] = text
        self.notify(self.warm, method, file, text)
        return self.compare_diagnostics()

    def compare_diagnostics(self):
        # Install dependency buffers first. This server never has to reuse
        # a reader's previous view of the dependency or its locations.
        self.fresh = self.start(Server(io.BytesIO(), stores=0))
        for path, source in reversed(self.overlays.items()):
            self.notify(self.fresh, "didOpen", path, source)
        actual = self.diagnostics(self.warm, self.visible)
        self.assertEqual(actual, self.diagnostics(self.fresh, {}))
        return actual

    def navigation(self, provider, checks):
        # The two providers have identical declarations. Only callers of
        # the selected one belong in the workspace edit.
        def spans(file):
            text = self.overlays[file] if file in self.overlays else file.read_text(encoding="utf-8")
            for line, source in enumerate(text.splitlines()):
                if "transform" in source:
                    column = source.index("transform")
                    yield {"start": {"line": line, "character": column},
                           "end": {"line": line, "character": column + len("transform")}}

        sites = {file.as_uri(): list(spans(file)) for file in (provider, self.reader)}
        if checks: sites[self.checks.as_uri()] = list(spans(self.checks))
        params = {"textDocument": {"uri": self.reader.as_uri()},
                  "position": sites[self.reader.as_uri()][-1]["start"]}
        for method, expected in (
                ("definition", [{"uri": provider.as_uri(), "range": sites[provider.as_uri()][0]}]),
                ("references", [{"uri": uri, "range": place} for uri in sorted(sites) for place in sites[uri]]),
                ("rename", {"changes": {uri: [{"range": place, "newText": "apply_value"} for place in ranges]
                                        for uri, ranges in sites.items()}})):
            request = {"method": "textDocument/" + method, "params": dict(params)}
            if method == "rename": request["params"]["newName"] = "apply_value"
            with self.subTest(method=method, provider=provider.name, checks=checks):
                self.assertEqual(self.fresh.handle(request), expected)
                self.assertEqual(self.warm.handle(request), expected)

    def test_move_retarget_repair_and_reverse_with_an_unopened_caller(self):
        self.assertFalse(self.update("didOpen", self.reader))
        self.navigation(self.library, True)
        self.assertFalse(self.update("didOpen", self.library))
        self.navigation(self.library, True)
        self.assertFalse(self.update("didChange", self.library, "// moved\n\n" + self.declaration))
        self.navigation(self.library, True)

        changed = "\n" + self.reader_text.replace("library", "other")
        self.assertFalse(self.update("didChange", self.reader, changed))
        self.assertFalse(self.update("didOpen", self.other))
        self.navigation(self.other, False)
        self.checks.write_text(self.checks_text.replace("library", "other"), encoding="utf-8")
        issue, = self.update("didChange", self.other, "pub fn transform(\n")[self.other.as_uri()]
        self.assertEqual(issue["code"], "E002")
        self.assertFalse(self.update("didChange", self.other, self.declaration))
        self.navigation(self.other, True)
        self.assertFalse(self.update("didChange", self.reader, self.reader_text))
        self.navigation(self.library, False)
        self.checks.write_text(self.checks_text, encoding="utf-8")
        self.assertFalse(self.update("didClose", self.library))
        self.navigation(self.library, True)

    def test_identical_open_still_checks_another_import_changed_on_disk(self):
        sibling = self.root / "sibling.crk"
        valid = "pub fn step() -> i32 { return 1 }\n"
        sibling.write_text(valid, encoding="utf-8")
        reader = "import sibling.{step}\n" + self.reader_text.replace("transform() }", "transform() + step() }")
        self.assertFalse(self.update("didOpen", self.reader, reader))
        self.assertFalse(self.update("didChange", self.reader, "\n" + reader))
        self.navigation(self.library, True)
        sibling.write_text("pub fn step(\n", encoding="utf-8")
        issue, = self.update("didOpen", self.library)[sibling.as_uri()]
        self.assertEqual(issue["code"], "E002")
        # A failed parse can stop before the library import. Notify the
        # actual repair and verify the diagnostic clears before another edit.
        sibling.write_text(valid, encoding="utf-8")
        self.warm.handle({"method": "workspace/didChangeWatchedFiles", "params": {
            "changes": [{"uri": sibling.as_uri(), "type": 2}]}})
        self.assertFalse(self.compare_diagnostics())
        self.assertEqual(self.visible[sibling.as_uri()], [])
        self.assertFalse(self.update("didClose", self.library))
        self.navigation(self.library, True)
