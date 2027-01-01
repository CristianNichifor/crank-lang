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

    def test_open_only_substitutes_populated_call_effects(self):
        calls, substitutions = [], []

        class Counted(arena.ArenaProvenance):
            def call(self, node, constructor):
                if node.children[0].value in self.summaries:
                    calls.append(node.children[0].value)
                return super().call(node, constructor)

            def substitute_atoms(self, atoms, actuals):
                substitutions.append(("atoms", bool(atoms)))
                return super().substitute_atoms(atoms, actuals)

            def substitute_effects(self, atoms, providers, actuals):
                substitutions.append(("effects", bool(atoms)))
                return super().substitute_effects(atoms, providers, actuals)

            def substitute_pv(self, pv, actuals):
                substitutions.append(("pv", bool(pv)))
                return super().substitute_pv(pv, actuals)

        with patch.object(arena, 'ArenaProvenance', Counted):
            server = self.open(self.text)
        self.assertIn(str(self.path), server.stores.held)
        self.assertGreater(len(calls), len(substitutions))
        self.assertEqual({kind for kind, present in substitutions if present}, {"atoms", "effects", "pv"})
        self.assertTrue(all(present for _, present in substitutions))

        with patch.object(arena.ArenaProvenance, 'uses_actuals', return_value=True):
            eager = self.open(self.text)
        self.assertEqual(server.published, eager.published)
        invalid = self.text.replace("    print(data.len)\n", "").replace("    return", "    print(data.len)\n    return")
        for version, text in enumerate((invalid, self.text), 2):
            server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": {"uri": self.path.as_uri(), "version": version},
                "contentChanges": [{"text": text}]}})
            self.assertEqual(server.published, self.open(text, stores=0).published)
            self.assertEqual([d["code"] for d in server.published[str(self.path)][str(self.path)]],
                             ["E172"] if text == invalid else [])

    def test_recursive_summary_growth_reenables_argument_collection(self):
        from dataclasses import fields
        # Every new summary field must explicitly be classified as an
        # unconditional fact or an effect needing the caller's arguments.
        for field in fields(arena.Summary):
            with self.subTest(field=field.name):
                summary = arena.Summary()
                self.assertFalse(arena.ArenaProvenance.uses_actuals(summary))
                setattr(summary, field.name, True)
                self.assertEqual(arena.ArenaProvenance.uses_actuals(summary),
                                 field.name not in {"checked", "constructs", "unknown_foreign"})
