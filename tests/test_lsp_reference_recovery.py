"""References refresh before rename after open-buffer and resolver changes."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Server


class ReferenceRecoveryTests(unittest.TestCase):
    def test_unopened_checks_follow_two_moves_and_competing_helper(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            library = root / "library.crk"
            checks = root / "checks.crk"
            helper = root / "helper.crk"
            declaration = "pub fn transform() -> i32 { return 7 }\n"
            helper_source = "pub fn expected() -> i32 { return 7 }\n"
            checks_source = (
                "import helper.{expected}\n"
                "import library.{transform}\n"
                "fn call() -> i32 { return transform() }\n"
                'test "result" { assert_equal(transform(), expected()) }\n'
            )
            first = "fn first() {}\n"
            second = "fn second() {}\n"
            original = declaration + first + second
            for file, text in ((library, original), (helper, helper_source), (checks, checks_source)):
                file.write_text(text, encoding="utf-8")
            document = {"uri": library.as_uri()}

            def open_library(server, text):
                server.handle({"method": "initialize", "params": {"rootUri": root.as_uri()}})
                server.handle({"method": "textDocument/didOpen", "params": {
                    "textDocument": {**document, "text": text},
                }})
                return server

            def span(line, text):
                start = text.index("transform")
                return {"start": {"line": line, "character": start},
                        "end": {"line": line, "character": start + len("transform")}}

            checks_spans = [span(line, text) for line, text in enumerate(checks_source.splitlines())
                            if "transform" in text]
            warmed = open_library(Server(io.BytesIO()), original)

            def compare(text, line, *, valid=True):
                fresh = open_library(Server(io.BytesIO(), stores=0), text)
                declaration_span = span(line, text.splitlines()[line])
                sites = {library.as_uri(): [declaration_span]}
                if valid:
                    sites[checks.as_uri()] = checks_spans
                params = {"textDocument": document, "position": declaration_span["start"]}
                requests = (
                    ("textDocument/references", params,
                     [{"uri": uri, "range": site} for uri in sorted(sites) for site in sites[uri]]),
                    ("textDocument/rename", {**params, "newName": "transform_value"},
                     {"changes": {uri: [{"range": site, "newText": "transform_value"} for site in ranges]
                                  for uri, ranges in sites.items()}}),
                )
                for method, parameters, expected in requests:
                    with self.subTest(method=method, line=line, valid=valid):
                        request = {"method": method, "params": parameters}
                        self.assertEqual(warmed.handle(request), expected)
                        self.assertEqual(fresh.handle(request), expected)

            compare(original, 0)
            for line, text in ((1, first + declaration + second), (2, first + second + declaration)):
                warmed.handle({"method": "textDocument/didChange", "params": {
                    "textDocument": document, "contentChanges": [{"text": text}],
                }})
                compare(text, line)

            competing = helper.with_name("helper.native.crk")
            competing.write_text(helper_source, encoding="utf-8")
            compare(first + second + declaration, 2, valid=False)
            competing.unlink()
            compare(first + second + declaration, 2)

    def test_reference_store_is_bounded_and_falls_back_without_publishing(self):
        from crank_lang.tooling.lsp_index import IndexStore
        from crank_lang.tooling.lsp_store import NeedsWhole

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            library = root / "lib.crk"
            original = "pub fn value() -> i32 { return 7 }\n"
            library.write_text(original)
            clients = [root / "a.crk", root / "b.crk"]
            for entry in clients:
                entry.write_text("import lib.{value}\nfn main() { print(value()) }\n")
            document = {"uri": library.as_uri()}
            server = Server(io.BytesIO(), stores=1)
            server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {**document, "text": original}}})

            def references(line):
                return server.handle({"method": "textDocument/references", "params": {
                    "textDocument": document, "position": {"line": line, "character": 9}}})

            self.assertEqual(len(references(0)), 5)
            self.assertFalse(server.reference_stores.held)
            server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": document, "contentChanges": [{"text": "\n" + original}]}})
            expected = references(1)
            self.assertEqual(len(expected), 5)
            self.assertEqual(set(server.reference_stores.held), {str(clients[0])})
            self.assertEqual(set(server.stores.held), {str(library)})
            self.assertEqual(set(server.published), {str(library)})
            with patch.object(IndexStore, "index", side_effect=NeedsWhole) as index:
                self.assertEqual(references(1), expected)
                index.assert_called_once()
            self.assertFalse(server.reference_stores.held)
            self.assertEqual(set(server.scanned), set(map(str, clients)))
            self.assertEqual(set(server.published), {str(library)})
            server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": document, "contentChanges": [{"text": original}]}})
            self.assertEqual(len(references(0)), 5)
            self.assertEqual(len(server.reference_stores.held), 1)
            store = server.reference_stores.held[str(clients[0])][0]
            for edit in range(3):
                server.handle({"method": "textDocument/didChange", "params": {
                    "textDocument": document,
                    "contentChanges": [{"text": original + f"// error_name {edit}\n"}]}})
                self.assertEqual(len(references(0)), 5)
                self.assertIs(server.reference_stores.held[str(clients[0])][0], store)
                self.assertEqual(set(store.index.naming), {store.held[library][2]})
            server.handle({"method": "textDocument/didClose", "params": {"textDocument": document}})
            self.assertFalse(server.reference_stores.held)
