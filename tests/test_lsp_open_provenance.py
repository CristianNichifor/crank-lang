"""Initial module checks need provenance, but never export their lowered IR."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.semantics import arena_provenance as arena
from crank_lang.tooling.lsp_server import Server


class OpenProvenanceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        (root / "crank.toml").write_text('[permissions]\nproject = ["output"]\n')
        self.path = root / "main.crk"
        (root / "worker.crk").write_text(
            'import "base:mem"\n'
            'pub fn allocate(space: mut Arena) -> mem.Error!Buffer(u8) {\n'
            '    return try buffer.reserve(u8, mut space, 1)\n'
            '}\n')
        self.text = ('import "base:mem"\nimport "core:bytes"\nimport "project:worker"\n'
                     'fn main() -> mem.ArenaError!void {\n'
                     '    mut heap = system_allocator()\n'
                     '    mut space = try arena(mut heap, 64)\n'
                     '    let data = try worker.allocate(mut space)\n'
                     '    print(data.len)\n'
                     '    arena_reset(mut space)\n'
                     '    return\n}\n')

    def open(self, text, stores=4):
        self.path.write_text(text)
        server = Server(io.BytesIO(), stores=stores)
        server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": self.path.as_uri(), "text": text}}})
        return server

    def test_skip_only_discarded_ir_descriptions(self):
        with patch.object(arena, 'describe', wraps=arena.describe) as describe:
            server = self.open(self.text)
            self.assertFalse(any(server.published[str(self.path)].values()))
            store = server.stores.held[str(self.path)][0]
            self.assertIn(self.path.with_name("worker.crk"), store.modules)
            describe.assert_not_called()
            # Ordinary lowering after the editor check must still export every mark.
            fresh = self.open(self.text, stores=0)
            ir = fresh.analysis(str(self.path))._lowered()
            self.assertIn("owner_effects", ir.functions["main"].attrs)
            self.assertTrue(any("owner_provenance" in item for item in ir.binding_info.values()))
            self.assertGreater(describe.call_count, 0)
        self.assertEqual(server.published, fresh.published)
        for method in ("definition", "references"):
            request = {"method": "textDocument/" + method, "params": {
                "textDocument": {"uri": self.path.as_uri()}, "position": {"line": 6, "character": 29}}}
            expected = fresh.handle(request)
            self.assertTrue(expected)
            self.assertEqual(server.handle(request), expected)

    def test_verification_still_builds_complete_provenance(self):
        from crank_lang.ir.pass_verify import verification
        with verification("editor"), patch.object(arena, 'describe', wraps=arena.describe) as describe:
            server = self.open(self.text)
            self.assertIn(str(self.path), server.stores.held)
            self.assertGreater(describe.call_count, 0)
        self.assertEqual(server.published, self.open(self.text, stores=0).published)

    def test_reject_reset_while_imported_buffer_is_live(self):
        text = self.text.replace("    print(data.len)\n", "").replace("    return", "    print(data.len)\n    return")
        server = self.open(text)
        fresh = self.open(text, stores=0)
        self.assertEqual(server.published, fresh.published)
        self.assertEqual([d["code"] for d in server.published[str(self.path)][str(self.path)]], ["E172"])
