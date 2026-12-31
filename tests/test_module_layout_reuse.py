"""Synthetic layout line bundles for the module recorder, without C emission."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.incremental import module_c


class LayoutReuseTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(module_c.REASONS))
        self.store = SimpleNamespace(sources={}, keep_lowered=SimpleNamespace())

    def request(self, names, *, inner="u8", mode="hosted", publish=True):
        token = Token("name", "Box", 0, 0, 1, 1)
        field = Node("field", token, "size", attrs={"type": Ty(inner)})
        record = Node("type", token, "Inner", [field])
        ir = SimpleNamespace(functions={}, records={"Inner": record}, closure_environments={}, must_consume=(),
                             must_close=(), module_names={}, made_names={}, foreign_functions={},
                             native_providers={}, exports={})
        backend = SimpleNamespace(ir=ir, audit_ir=False, trap_reports=False, release_reports=False,
                                  debug_lines=mode == "debug", no_trap=False, memory_limit=None,
                                  provider_enabled=False, task_file_pair_experiment=False,
                                  ctype=names.__getitem__, layout_assertion_lines={})
        emission = module_c.Emission(self.store, ir)
        recorder = module_c._Recorder(backend, emission.held, emission.transaction.contents)
        facts = recorder._program_facts()
        recorder.environment = None if facts is None else (mode, facts)
        recorder.reuse_layouts(list(names))
        hits = backend.layout_assertion_lines.copy()
        self.assertEqual(len(hits), 2 * recorder.layout_hits)
        for ty in names:
            for target in ("wasm32", "native64"):
                expected = (f"{target} {names[ty]} {inner}",)
                self.assertEqual(backend.layout_assertion_lines.setdefault((ty, target), expected), expected)
        if publish:
            emission.transaction.staged_references = ({}, {})
            emission._publish(recorder)
        return hits

    def test_assertions_use_one_ordered_snapshot_for_both_targets(self):
        types = [Ty("Box"), Ty("Pair")]
        backend = SimpleNamespace(layout_types=Mock(return_value=types),
                                  layout_assertion=lambda ty, target: [f"{target} {ty}"])
        source = CBackend.layout_assertions(backend)
        self.assertEqual(source, CBackend.layout_assertions(backend, types))
        backend.layout_types.assert_called_once_with()
        self.assertEqual([line for line in source.splitlines() if not line.startswith(("#", "_"))],
                         ["wasm32 Box", "wasm32 Pair", "native64 Box", "native64 Pair"])

    def test_equal_types_reuse_both_targets_and_dropped_types_leave(self):
        box, pair = Ty("Box"), Ty("Pair")
        self.assertEqual(self.request({box: "box", pair: "pair"}), {})
        before = self.store.keep_lowered.c
        hits = self.request({Ty("Box"): "box"})
        self.assertIs(hits[box, "wasm32"], before.layouts[box][1])
        self.assertIs(hits[box, "native64"], before.layouts[box][2])
        self.assertNotIn(pair, self.store.keep_lowered.c.layouts)
        self.assertEqual(self.request({pair: "pair"}), {})

    def test_nested_record_mode_and_spelling_changes_miss(self):
        names = {Ty("Box"): "box"}
        self.request(names)
        self.assertEqual(self.request(names, inner="u64"), {})
        self.assertEqual(self.request(names, mode="freestanding", inner="u64"), {})
        self.assertEqual(self.request({Ty("Box"): "renamed"}, mode="freestanding", inner="u64"), {})
        self.assertEqual(self.request(names, mode="debug"), {})
        self.assertFalse(self.store.keep_lowered.c.layouts)

    def test_unpublished_requests_leave_the_previous_generation_in_place(self):
        names = {Ty("Box"): "box"}
        self.request(names)
        before = self.store.keep_lowered.c
        self.request(names, inner="i32", publish=False)
        self.assertIs(self.store.keep_lowered.c, before)
        self.assertEqual(len(self.request(names)), 2)

    def test_budget_skips_large_types_and_charges_a_reused_pair_once(self):
        small = Ty("Box")
        self.request({small: "box"})
        size = self.store.keep_lowered.c.layouts[small][3]
        names = {Ty("Huge"): "x" * size, small: "box", Ty("Other"): "other"}
        with patch.object(module_c, "LAYOUT_BYTES", size):
            self.request(names)
            self.assertEqual(set(self.store.keep_lowered.c.layouts), {small})
            self.assertEqual(len(self.request(names)), 2)
        with patch.object(module_c, "LAYOUT_BYTES", size - 1):
            self.request(names)
            self.assertFalse(self.store.keep_lowered.c.layouts)
