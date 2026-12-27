"""Workspace references share dependency reads within a request."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch

from crank_lang.tooling.lsp_server import Server


class WorkspaceLookupTests(unittest.TestCase):
    def test_candidate_filter_keeps_shared_dependency_read(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            declaration = root / "decl.crk"
            source = "pub fn value() -> i32 { return 7 }\n"
            declaration.write_text(source)
            dependency = root / "b_shared.crk"
            dependency.write_text("pub fn delta() -> i32 { return 1 }\n")
            importers = [root / name for name in ("a_client.crk", "c_client.crk")]
            for importer in importers:
                importer.write_text("import decl.{value}\nimport b_shared.{delta}\n"
                                    "fn main() { print(value() + delta()) }\n")

            server = Server(io.BytesIO())
            document = {"uri": declaration.as_uri(), "text": source}
            server.handle({"method": "textDocument/didOpen", "params": {"textDocument": document}})
            params = {"textDocument": document, "position": {"line": 0, "character": 9}}
            expected = server.references(params)
            self.assertEqual({ref["uri"] for ref in expected},
                             {file.as_uri() for file in (declaration, *importers)})

            with patch.object(server, "text_of", wraps=server.text_of) as read:
                self.assertEqual(server.references(params), expected)
                self.assertEqual(read.call_args_list.count(call(str(dependency))), 1)

            dependency.write_text("pub fn delta(\n")
            self.assertEqual({ref["uri"] for ref in server.references(params)}, {declaration.as_uri()})

    def test_workspace_rename_checks_importer_once_with_symlink_alias(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            declaration = root / "decl.crk"
            source = "pub fn value() -> i32 { return 7 }\n"
            declaration.write_text(source)
            importer = root / "client.crk"
            importer.write_text("import decl.{value}\nfn main() { print(value()) }\n")
            alias = root / "alias.crk"
            try:
                alias.symlink_to(importer)
            except (OSError, NotImplementedError) as error:
                self.skipTest(f"cannot create a symlink: {error}")

            server = Server(io.BytesIO())
            document = {"uri": declaration.as_uri(), "text": source}
            server.handle({"method": "textDocument/didOpen", "params": {"textDocument": document}})
            params = {"textDocument": document, "position": {"line": 0, "character": 9}, "newName": "number"}
            with patch.object(server, "analyse_overlay", wraps=server.analyse_overlay) as analyse:
                edits = server.rename(params)["changes"]
                self.assertEqual(set(edits), {declaration.as_uri(), importer.as_uri()})
                self.assertEqual([held.args[0] for held in analyse.call_args_list],
                                 [str(declaration), str(importer)])
