"""Workspace references must validate the current pins before reusing an index."""
import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.lockfile import lock_command
from crank_lang.tooling.lsp_server import Server


class WorkspacePinTests(unittest.TestCase):
    def test_workspace_references_validate_pinned_bytes_and_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project, library = root / "app", root / "lib"
            project.mkdir()
            library.mkdir()
            declaration = project / "decl.crk"
            declaration.write_text("pub fn value() -> i32 { return 7 }\n")
            helper = library / "helper.crk"
            original = b"pub fn delta() -> i32 { return 1 }\n"
            helper.write_bytes(original)
            importer = project / "use.crk"
            importer.write_text('import decl.{value}\nimport "ext:helper"\n'
                                'fn main() { print(value() + helper.delta()) }\n')
            (project / "crank.toml").write_text('[collections]\next = "../lib"\n')
            self.assertEqual(lock_command(project, out=lambda _: None), 0)
            lock = project / "crank.lock"
            valid_lock = lock.read_bytes()

            document = {"uri": declaration.as_uri(), "text": declaration.read_text()}
            params = {"textDocument": document, "position": {"line": 0, "character": 9}}

            def open_server():
                server = Server(io.BytesIO())
                server.initialize({"rootUri": root.as_uri()})
                server.handle({"method": "textDocument/didOpen", "params": {"textDocument": document}})
                return server

            warm = open_server()

            def compare(includes_importer):
                expected = open_server().references(params)
                self.assertEqual(importer.as_uri() in {item["uri"] for item in expected}, includes_importer)
                self.assertEqual(warm.references(params), expected)

            compare(True)
            cached = warm.scanned[str(importer)]
            compare(True)
            self.assertIs(warm.scanned[str(importer)], cached)
            helper.write_bytes(original.replace(b"\n", b"\r\n"))
            compare(False)
            helper.write_bytes(original)
            compare(True)
            lock.write_bytes(b"lock = 0\n")
            compare(False)
            lock.write_bytes(valid_lock)
            compare(True)
