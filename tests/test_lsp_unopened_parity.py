"""Navigation parity across overlay and disk edits in a workspace with tests."""
import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.lsp_server import Server


class UnopenedImporterParityTests(unittest.TestCase):
    def test_test_and_function_uses_follow_library_and_transitive_edits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            library = root / "library.crk"
            checks = root / "checks.crk"
            leaf = root / "data.crk"
            original = "pub fn normalize() -> i32 { return 7 }\n"
            valid_leaf = "pub fn input_size() -> i32 { return 7 }\n"
            checks_text = (
                "import library.{normalize}\n"
                "import setup.{expected}\n"
                "fn normalized() -> i32 { return normalize() }\n"
                'test "normalized result" { assert_equal(normalize(), expected()) }\n'
            )
            for file, text in (
                (library, original),
                (checks, checks_text),
                (root / "setup.crk", "import data.{input_size}\npub fn expected() -> i32 { return input_size() }\n"),
                (leaf, valid_leaf),
                (root / "other.crk", original + 'test "other" { assert_equal(normalize(), 7) }\n'),
                (root / "notes.crk", "// normalize appears here only as text.\n"),
            ):
                file.write_text(text, encoding="utf-8")

            document = {"uri": library.as_uri()}

            def open_library(server, text):
                server.handle({"method": "initialize", "params": {"rootUri": root.as_uri()}})
                server.handle({"method": "textDocument/didOpen", "params": {
                    "textDocument": {**document, "text": text},
                }})
                return server

            warmed = open_library(Server(io.BytesIO()), original)

            def span(line, start):
                return {"start": {"line": line, "character": start},
                        "end": {"line": line, "character": start + len("normalize")}}

            def compare(text, declaration, *, checks_valid, rename_first=False):
                fresh = open_library(Server(io.BytesIO(), stores=0), text)
                declaration_range = span(declaration, original.index("normalize"))
                sites = {library.as_uri(): [declaration_range]}
                if checks_valid:
                    lines = checks_text.splitlines()
                    sites[checks.as_uri()] = [
                        span(0, lines[0].index("normalize")),
                        span(2, lines[2].index("normalize(")),
                        span(3, lines[3].index("normalize(")),
                    ]
                params = {"textDocument": document, "position": declaration_range["start"]}
                requests = [
                    ("textDocument/references", params,
                     [{"uri": uri, "range": site} for uri in sorted(sites) for site in sites[uri]]),
                    ("textDocument/rename", {**params, "newName": "normalize_value"},
                     {"changes": {uri: [{"range": site, "newText": "normalize_value"} for site in ranges]
                                  for uri, ranges in sites.items()}}),
                ]
                if rename_first:
                    requests.reverse()
                for method, parameters, expected in requests:
                    with self.subTest(method=method, declaration=declaration, checks_valid=checks_valid):
                        request = {"method": method, "params": parameters}
                        self.assertEqual(fresh.handle(request), expected)
                        self.assertEqual(warmed.handle(request), expected)

            compare(original, 0, checks_valid=True)
            moved = "// Move the declaration in the editor only.\n\n" + original
            warmed.handle({"method": "textDocument/didChange", "params": {
                "textDocument": document, "contentChanges": [{"text": moved}],
            }})
            self.assertEqual(library.read_text(encoding="utf-8"), original)
            compare(moved, 2, checks_valid=True)

            # The closed leaf is reached through setup. No editor notification is sent.
            leaf.write_text("pub fn input_size(\n", encoding="utf-8")
            compare(moved, 2, checks_valid=False, rename_first=True)
            leaf.write_text(valid_leaf, encoding="utf-8")
            compare(moved, 2, checks_valid=True)

            warmed.handle({"method": "textDocument/didChange", "params": {
                "textDocument": document, "contentChanges": [{"text": original}],
            }})
            compare(original, 0, checks_valid=True, rename_first=True)
