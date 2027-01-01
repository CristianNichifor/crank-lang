"""Language names in strings should not force native evidence walks in importers."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import _NATIVE_ONLY_SPELLINGS, native_only_feature_token
from crank_lang.incremental.module_store import WORDS, source_words
from crank_lang.tooling.lsp_server import Server


class NativeWordTests(unittest.TestCase):
    def test_only_discard_native_candidates_outside_tokens(self):
        for word in _NATIVE_ONLY_SPELLINGS:
            with self.subTest(word=word):
                noise = f'// {word}\r\n// {word}\n'
                self.assertNotIn(word, source_words(noise))
                self.assertIn(word, source_words(noise + f'"//" {word} // trailing'))
                self.assertIn(word, source_words(noise + ' ' * 4097 + word))
        for word in set(WORDS).difference(_NATIVE_ONLY_SPELLINGS):
            self.assertIn(word, source_words('// unsafe ' + word))

    def test_formatter_like_import_and_edit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            main, worker = root / 'main.crk', root / 'worker.crk'
            (root / 'crank.toml').write_text('[permissions]\nproject = ["output"]\n')
            worker.write_text('pub fn word() -> []u8 { return "NativeAllocator" }\n// unsafe\n')
            text = ('import "core:bytes"\nimport "project:worker"\nfn main() {\n'
                    '    let external = worker.word()\n    let _ = "extern"\n'
                    '    print(external.len)\n}\n')
            main.write_text(text)

            def opened(stores):
                server = Server(io.BytesIO(), stores=stores)
                server.handle({"method": "textDocument/didOpen", "params": {
                    "textDocument": {"uri": main.as_uri(), "text": text}}})
                return server

            with patch('crank_lang.ir.ir.native_only_feature_token', wraps=native_only_feature_token) as scan:
                server = opened(4)
                self.assertFalse(any(server.published[str(main)].values()))
                store = server.stores.held[str(main)][0]
                self.assertIn(worker, store.modules)
                scan.assert_not_called()
            self.assertEqual(server.published, opened(0).published)
            text += 'fn hidden(a: mut NativeAllocator) -> i32 { return 1 }\n'
            with patch('crank_lang.ir.ir.native_only_feature_token', wraps=native_only_feature_token) as scan:
                server.handle({"method": "textDocument/didChange", "params": {
                    "textDocument": {"uri": main.as_uri(), "version": 2}, "contentChanges": [{"text": text}]}})
                self.assertTrue(scan.called)
            self.assertIn("NativeAllocator", store.held[main][3])
            self.assertEqual(server.published, opened(0).published)
