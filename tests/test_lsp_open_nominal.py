"""Share display work while capturing uses of imported enum variants."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.tooling import lsp_index, lsp_server


class OpenNominalTests(unittest.TestCase):
    def test_imported_word_references_keep_fresh_answers(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "crank.toml").write_text("")
            path = root / "main.crk"
            words = Path(__file__).resolve().parents[1] / "applications/formatter/syntax/words.crk"
            (root / "words.crk").write_text(words.read_text().partition("\n")[2])
            text = ('import "core:bytes"\nimport "project:words"\n' +
                    ''.join(f'fn read{i}() -> words.Word {{ return words.Word.Other }}\n' for i in range(32)) +
                    'fn main() {}\n')
            path.write_text(text)
            document = {"uri": path.as_uri()}
            request = {"method": "textDocument/didOpen", "params": {"textDocument": {**document, "text": text}}}
            server, fresh = lsp_server.Server(io.BytesIO()), lsp_server.Server(io.BytesIO(), stores=0)
            targets = []
            site = lsp_index._Sink.site

            def observe(sink, token, name):
                if sink.file == str(path) and name == "Other" and token.file != str(path):
                    targets.append(token)
                return site(sink, token, name)

            with (patch.object(lsp_server, "_RENAMED", wraps=lsp_server._RENAMED) as renamed,
                  patch.object(lsp_index._Sink, "site", observe)):
                server.handle(request)
            fresh.handle(request)
            self.assertIn(str(path), server.stores.held)
            self.assertFalse(any(server.published[str(path)].values()))
            self.assertEqual(server.published, fresh.published)
            for method in ("hover", "definition", "references"):
                query = {"method": "textDocument/" + method, "params": {
                    "textDocument": document, "position": {"line": 2, "character": 46}}}
                expected = fresh.handle(query)
                self.assertTrue(expected)
                self.assertEqual(server.handle(query), expected)
            self.assertEqual(sum(call.args[0] == "Other" for call in renamed.fullmatch.call_args_list), 0)
            self.assertEqual(len(targets), 1)
            for edited in (text.replace("Word.Other", "Word.Missing", 1), text):
                for instance in (server, fresh):
                    instance.handle({"method": "textDocument/didChange", "params": {
                        "textDocument": document, "contentChanges": [{"text": edited}]}})
                self.assertEqual(server.published, fresh.published)
                self.assertEqual(bool(server.published[str(path)][str(path)]), edited != text)

    def test_repeated_nominal_types_and_distinct_runtime_tags(self):
        source = {"main": "x x x x x"}
        sink = lsp_index._Sink(source, "main", frozenset())
        fresh = lsp_server.SymbolIndex(source)
        field = Node("field", Token("id", "x", 0, 1, 1, 1, "main"), "x")
        with sink.checking(None), patch.object(lsp_index, "spell", wraps=lsp_index.spell) as spell:
            for start, ty in zip((2, 4, 6, 8), (Ty("i64"), Ty("i64"), Ty("i64", size="time.Clock"), Ty("i64"))):
                for index in (fresh, sink):
                    index.reference(Token("id", "x", start, start + 1, 1, start + 1, "main"), "x", field, ty)
        self.assertEqual(sink.occurrences, fresh.occurrences)
        self.assertEqual(spell.call_count, 3)
