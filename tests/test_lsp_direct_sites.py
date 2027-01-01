"""Resolve local identifier sites from the current module during capture."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Token
from crank_lang.tooling import lsp_index, lsp_server
from crank_lang.tooling.lsp_store import Superseded


class DirectSites(unittest.TestCase):
    def test_exact_and_relocated_names_match_search(self):
        for text, start, name in [
            ("(id)", 1, "id"), ("id", 0, "id"), ("id2 id", 0, "id"), ("_id id", 1, "id"),
            ("λid id", 1, "id"), ("idλ id", 0, "id"), ("id\nid", 2, "id"),
            ("  id", 0, "id"), ("id", 0, "m2__id"), ("id", 0, "@template_9_id"),
            ("id", -1, "id"), ("id", 10, "id"), ("😀 id", 2, "id"),
        ]:
            with self.subTest(text=text, start=start, name=name):
                sink = lsp_index._Sink({"main": text}, "main", ())
                token = Token("id", name, start, start + len(name), 1, 1, "main")
                with sink.checking(None):
                    self.assertEqual(sink.site(token, name), lsp_server.SymbolIndex.site(sink, token, name))

    def test_interrupt_and_reuse_after_relocation(self):
        sink = lsp_index._Sink({"main": "id"}, "main", ())
        token = Token("id", "id", 0, 2, 1, 1, "main")
        with self.assertRaises(Superseded), sink.checking(lambda: True):
            sink.site(token, "id")
        self.assertIsNone(sink._local_source)
        sink.sources = {"main": "  id"}
        with sink.checking(None):
            self.assertEqual(sink.site(token, "id"), ("main", 2, 4))

    def test_open_edit_and_undo_preserve_navigation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "crank.toml").write_text("")
            path = root / "main.crk"
            text = ('import "core:bytes"\nfn size(n: i32) -> i32 { return n + n }\n'
                    'fn main() -> i32 { return size(1) }\n')
            path.write_text(text)
            document = {"uri": path.as_uri()}
            request = {"method": "textDocument/didOpen", "params": {"textDocument": {**document, "text": text}}}
            server, fresh = lsp_server.Server(io.BytesIO()), lsp_server.Server(io.BytesIO(), stores=0)
            sites = []
            site = lsp_index._Sink.site

            def counted(sink, token, name):
                sites.append(name)
                return site(sink, token, name)

            with (patch.object(lsp_index._Sink, "site", counted),
                  patch.object(lsp_server, "name_span", wraps=lsp_server.name_span) as search):
                server.handle(request)
            fresh.handle(request)
            self.assertIn(str(path), server.stores.held)
            self.assertGreater(len(sites), 0)
            self.assertLess(search.call_count, len(sites) // 2)
            for edited in (None, text.replace("n + n", "n + nope"), text):
                if edited is not None:
                    for current in (server, fresh):
                        current.handle({"method": "textDocument/didChange", "params": {
                            "textDocument": document, "contentChanges": [{"text": edited}]}})
                self.assertEqual(server.published, fresh.published)
                if edited and edited != text:
                    self.assertTrue(any(server.published[str(path)].values()))
                    continue
                self.assertFalse(any(server.published[str(path)].values()))
                for method in ("hover", "definition", "references"):
                    query = {"method": "textDocument/" + method, "params": {
                        "textDocument": document, "position": {"line": 1, "character": 32}}}
                    answer = fresh.handle(query)
                    self.assertTrue(answer)
                    self.assertEqual(server.handle(query), answer)
