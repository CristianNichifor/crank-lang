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

    def test_open_evaluates_direct_loans_once_when_summary_needs_no_arguments(self):
        def opening(text, skip):
            visits = []

            class Observed(arena.ArenaProvenance):
                skip_unused_places = skip

                def address(self, node, *args):
                    if self.function_node.value == "main":
                        visits.append(node.kind)
                    return super().address(node, *args)

            with patch.object(arena, 'ArenaProvenance', Observed):
                server = self.open(text)
            return server, visits

        helpers = ("fn count_bytes(input: []u8) -> usize { return input.len }\n"
                   "fn count_buffer(input: ref Buffer(u8)) -> usize { return input.len }\n")
        calls = "    let part = view(data)\n" + "    print(count_bytes(part), count_buffer(ref data))\n" * 8
        text = self.text.replace("fn main", helpers + "fn main").replace("    print(data.len)\n", calls)
        for invalid in (False, True):
            with self.subTest(invalid=invalid):
                source = text.replace("    return", "    print(data.len)\n    return") if invalid else text
                before, eager = opening(source, False)
                server, current = opening(source, True)
                self.assertEqual(server.published, before.published)
                self.assertEqual([d["code"] for d in server.published[str(self.path)][str(self.path)]],
                                 ["E172"] if invalid else [])
                self.assertGreaterEqual(len(eager) - len(current), 16)
                self.assertGreaterEqual(current.count("name"), 8)  # ref still reads its backing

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

    def test_only_stores_and_fixed_regions_need_an_editor_scope_map(self):
        def opening(text, eager):
            indexed, runs = [], []

            class Observed(arena.ArenaProvenance):
                def run(self):
                    if eager and not self.export_effects and not self.nodes:
                        self.index_functions(self.ir.functions.values())
                    return super().run()

                def index_scope(self, body, scope):
                    if len(scope) == 1: indexed.append(scope[0])
                    return super().index_scope(body, scope)

                def function(self, function):
                    runs.append(function.value)
                    return super().function(function)

            with patch.object(arena, 'ArenaProvenance', Observed):
                server = self.open(text)
            return server, indexed, runs

        helpers = ''.join(f'fn read{i}(a: []u8) -> usize {{ return a.len }}\n' for i in range(32))
        for statement in ('', '    mut data2 = try worker.allocate(mut space)\n'
                              '    try buffer.push(mut data2, 1)\n',
                          '    mut raw = [64]u8 { repeat 1 }\n'
                          '    mut region = try arena_from_slice(mut raw)\n'
                          '    print(arena_remaining(mut region))\n'):
            with self.subTest(statement=statement):
                text = self.text.replace("fn main", helpers + "fn main").replace("    return", statement + "    return")
                before, eager, runs = opening(text, True)
                server, lazy, current = opening(text, False)
                self.assertIn(str(self.path), server.stores.held)
                self.assertFalse(any(server.published[str(self.path)].values()))
                self.assertEqual(server.published, before.published)
                self.assertEqual(current, runs)
                self.assertGreaterEqual(len(eager) - len(lazy), 32)
                self.assertEqual(lazy.count("main"), int(bool(statement)))

    def test_cleanup_replay_visits_only_functions_with_editor_obligations(self):
        def replay(text, full):
            owners, regions = [], []
            verify = arena.verify_arena_cleanup

            class Owners(arena.ArenaCleanupVerifier):
                def block(self, body, *args, **kwargs):
                    owners.append(self.function.value)
                    return super().block(body, *args, **kwargs)

            class Regions(arena.RegionLoanVerifier):
                def block(self, body, *args, **kwargs):
                    regions.append(body)
                    return super().block(body, *args, **kwargs)

            def cleanup(ir, *, opening=None):
                verify(ir, opening=None if full else opening)

            with (patch.object(arena, 'verify_arena_cleanup', cleanup),
                  patch.object(arena, 'ArenaCleanupVerifier', Owners),
                  patch.object(arena, 'RegionLoanVerifier', Regions)):
                server = self.open(text)
            return server, owners, regions

        helpers = ''.join(f'fn read{i}(a: []u8) -> usize {{ return a.len }}\n' for i in range(32))
        text = self.text.replace("fn main", helpers + "fn main").replace(
            "    return", "    mut raw = [64]u8 { repeat 1 }\n"
            "    mut region = try arena_from_slice(mut raw)\n"
            "    print(arena_remaining(mut region))\n    return")
        server, owners, regions = replay(text, False)
        eager, all_owners, all_regions = replay(text, True)
        self.assertIn(str(self.path), server.stores.held)
        self.assertEqual(server.published, eager.published)
        self.assertIn("main", owners)
        self.assertEqual(len(regions), 1)
        self.assertGreaterEqual(len(all_owners) - len(owners), 32)
        self.assertGreaterEqual(len(all_regions) - len(regions), 32)
        for invalid in (text.replace('    print(data.len)\n', '').replace('    return', '    print(data.len)\n    return'),
                        text.replace('    print(arena_remaining', '    print(raw[0])\n    print(arena_remaining')):
            server, _, _ = replay(invalid, False)
            eager, _, _ = replay(invalid, True)
            self.assertTrue(any(server.published[str(self.path)].values()))
            self.assertEqual(server.published, eager.published)

    def test_deferred_index_preserves_loop_store_rejection(self):
        from crank_lang.frontend.frontend import Fault
        from tests.test_arena_provenance_passes import CARRIED, LIST, CHILDREN
        from tools.checks.conformance import checked

        self.path.write_text(CARRIED % (LIST, CHILDREN))
        analyze = arena.analyze_arena_provenance
        faults = []
        for export in (True, False):
            with (patch.object(arena, 'analyze_arena_provenance', lambda ir: analyze(ir, export_effects=export)),
                  self.assertRaises(Fault) as caught):
                checked(self.path)
            d = caught.exception.diagnostic
            self.assertEqual(d.code, "E172")
            faults.append((d.message, d.token, d.notes, d.hint))
        self.assertEqual(*faults)
