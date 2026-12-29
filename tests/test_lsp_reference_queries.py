"""Reusing an importer must not couple results to the previous query."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Server, uri_from_path


class ReferenceQueryTests(unittest.TestCase):
    def test_definition_then_references_reuses_only_the_current_cursor(self):
        with tempfile.TemporaryDirectory() as directory:
            main = Path(directory).resolve() / "main.crk"
            source = ("fn north() -> i32 { return 1 }\n"
                      "fn south() -> i32 { return 2 }\n"
                      "fn main() { print(north() + north() + south()) }\n")
            main.write_text(source)
            document = {"uri": main.as_uri()}
            server = Server(io.BytesIO())
            server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {**document, "text": source}}})
            position = {"line": 2, "character": 19}
            params = {"textDocument": document, "position": position}
            index = server.analysis(str(main)).index
            with patch.object(index, "at", wraps=index.at) as lookup:
                declaration = server.definition(params)
                with patch("crank_lang.tooling.lsp_server.uri_from_path", wraps=uri_from_path) as uri:
                    refs = server.references(params)
                    uri.assert_called_once_with(str(main))
                self.assertEqual(len(refs), 3)
                self.assertEqual(refs[:1], declaration)
                self.assertEqual(server.references({**params, "context": {"includeDeclaration": False}}), refs[1:])
                lookup.assert_called_once()
                position["character"] = 39
                self.assertEqual(len(server.references(params)), 2)
                self.assertEqual(lookup.call_count, 2)

            # Same cursor, different target after an unsaved change.
            edited = source.replace("+ south()", "+ north()")
            server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": document, "contentChanges": [{"text": edited}]}})
            updated = server.references(params)
            self.assertEqual(len(updated), 4)
            self.assertEqual(updated[:1], declaration)

    def test_change_symbols_at_the_same_position_then_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            library = root / "library.crk"
            north = "pub fn north() -> i32 { return 1 }\n"
            south = "pub fn south() -> i32 { return 2 }\n"
            original = north + south
            library.write_text(original)
            # Each name has a different direct caller. The path through
            # bridge also reaches both calls from a second entry.
            clients = {
                "a.crk": 'import "project:library" as lib\nfn read_a() -> i32 { return lib.north() }\n',
                "b.crk": 'import "project:library" as lib\nfn read_b() -> i32 { return lib.south() }\n',
                "bridge.crk": "import library.{north, south}\npub fn combined() -> i32 { return north() + south() }\n",
                "main.crk": 'import bridge.{combined}\nimport "project:library" as source\n'
                            'fn main() { print(combined() + source.north() + source.south()) }\n',
            }
            for name, text in clients.items():
                (root / name).write_text(text)

            document = {"uri": library.as_uri()}

            def open_library(server, text):
                server.handle({"method": "textDocument/didOpen", "params": {
                    "textDocument": {**document, "text": text}}})

            def compare(text, symbol, line):
                fresh = Server(io.BytesIO(), stores=0)
                open_library(fresh, text)
                params = {"textDocument": document, "position": {"line": line, "character": 8}}
                expected = []
                for file, source in sorted({**clients, library.name: text}.items()):
                    for index, row in enumerate(source.splitlines()):
                        if symbol in row:
                            start = row.index(symbol)
                            expected.append({"uri": (root / file).as_uri(), "range": {
                                "start": {"line": index, "character": start},
                                "end": {"line": index, "character": start + len(symbol)}}})
                replacement = symbol + "_value"
                changes = {}
                for site in expected:
                    changes.setdefault(site["uri"], []).append({"range": site["range"], "newText": replacement})
                for method, extra, result in (
                    ("references", {}, expected),
                    ("rename", {"newName": replacement}, {"changes": changes}),
                ):
                    request = {"method": "textDocument/" + method, "params": {**params, **extra}}
                    with self.subTest(method=method, symbol=symbol, source=text):
                        self.assertEqual(fresh.handle(request), result)
                        self.assertEqual(warmed.handle(request), result)

            warmed = Server(io.BytesIO())
            open_library(warmed, original)
            compare(original, "north", 0)
            compare(original, "south", 1)
            for text, first in ((south + north, "south"), (north + south, "north"), (south + north, "south")):
                warmed.handle({"method": "textDocument/didChange", "params": {
                    "textDocument": document, "contentChanges": [{"text": text}]}})
                compare(text, first, 0)

            warmed.handle({"method": "textDocument/didClose", "params": {"textDocument": document}})
            open_library(warmed, library.read_text())
            compare(original, "north", 0)
