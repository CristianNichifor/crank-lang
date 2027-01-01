"""Signature declaration replay on synthetic lowered types, without building any program."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.shared.backend_layouts import BackendLayouts
from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.incremental import module_c
from crank_lang.ir.stable_names import StableNames


BOX = Ty("m1__Box")
ITEM = Ty("Item")
BUFFER = Ty("buffer", ITEM)
SLICE = Ty("slice", ITEM)


class SignatureTypeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(module_c.REASONS))
        self.store = SimpleNamespace(sources={}, keep_lowered=SimpleNamespace())

    def request(self, params=(BOX, BUFFER), *, result=SLICE, inner="u8", passed=(), symbol="query",
                module="lib:one", using=None, publish=True, debug=False, fail=False):
        token = Token("name", "x", 0, 0, 1, 1)

        def record(name, ty):
            field = Node("field", token, "value", attrs={"type": ty})
            return Node("type", token, name, [field])

        bindings = [Node("param", token, f"x{i}", attrs={"type": ty, "binding": i,
                                                        "mutable": False, "readonly": True})
                    for i, ty in enumerate(params)]
        fn = Node("fn", token, "query", attrs={"params": bindings, "return": result, "using": using})
        records = {BOX.name: record(BOX.name, ITEM), ITEM.name: record(ITEM.name, Ty(inner))}
        ir = SimpleNamespace(functions={"query": fn}, records=records, closure_environments={}, must_consume=(),
                             must_close=(), module_names=("", module), made_names={}, foreign_functions={},
                             native_providers={}, exports={})
        backend = object.__new__(CBackend)
        vars(backend).update(ir=ir, audit_ir=False, trap_reports=False, release_reports=False, debug_lines=debug,
                             no_trap=False, memory_limit=None, provider_enabled=False, task_file_pair_experiment=False,
                             types={}, ctype_spellings={}, layouts=BackendLayouts(records), names=StableNames(ir.module_names),
                             external_functions={"query"}, function_symbols={"query": symbol}, _passed_buffers={"query": passed},
                             windows_slice_abi=False, preserved_recursive_functions=set(), typed_word_results=set(),
                             typed_void_results=set())
        emission = module_c.Emission(self.store, ir)
        recorder = module_c._Recorder(backend, emission.held, emission.transaction.contents)
        with patch.object(backend, "spell_ctype", wraps=backend.spell_ctype) as declare:
            headers = recorder.signature_headers()
            if recorder.signature_hits: declare.assert_not_called()
        observed = headers, list(backend.types.items()), backend.ctype_spellings.copy()
        # A body can declare more types, even when the request later fails.
        backend.ctype(Ty("slice", Ty("u16")))
        if fail: raise RuntimeError("failed emission")
        if publish:
            emission.transaction.staged_references = ({}, {})
            emission._publish(recorder)
        return observed, recorder.signature_hits

    def compare(self, hits, *args, **kwargs):
        observed, reused = self.request(*args, **kwargs)
        self.assertEqual(reused, hits)
        with patch.object(module_c, "SIGNATURE_BYTES", 0):
            fresh, _ = self.request(*args, publish=False, **kwargs)
        self.assertEqual(observed, fresh)
        return observed

    def test_exact_replay_recomputes_names_and_omits_body_types(self):
        original = self.compare(0)
        changed = self.compare(4, symbol="renamed")
        self.assertNotEqual(original[0], changed[0])
        self.assertEqual(original[1:], changed[1:])
        self.assertEqual(self.compare(4), original)

    def test_shorter_longer_reordered_and_descriptor_arguments(self):
        self.compare(0)
        self.compare(0, result=Ty("void"))
        self.compare(0)
        self.compare(0, (BUFFER, BOX))
        self.compare(0, (BUFFER, BOX), passed={0})
        self.compare(3, (BUFFER, BOX), passed={0})
        self.compare(0, (BUFFER, BOX), passed={0}, using=ITEM.name)
        self.compare(0, (), result=Ty("u32"))
        self.assertIsNone(self.store.keep_lowered.c.signature_types)

    def test_nested_record_names_and_disabled_modes(self):
        before = self.compare(0)
        self.assertNotEqual(before[1], self.compare(0, inner="u64")[1])
        self.assertEqual(before, self.compare(0))
        self.assertNotEqual(before[0], self.compare(0, module="lib:two")[0])
        self.compare(0, module="lib:two", debug=True)
        self.assertIsNone(self.store.keep_lowered.c.signature_types)

    def test_snapshot_charges_nested_arguments_and_deduplicates_equal_roots(self):
        def snapshot(ty):
            return module_c._signature_snapshot((b"facts",), [ty, Ty(ty.name, args=ty.args)], {ty: "T"}, {})

        small = snapshot(Ty("fn", args=(Ty("u8"),)))
        self.assertIs(small.roots[0], small.roots[1])
        nested = Ty("fn", args=(Ty("array", Ty("long_name" * 100), 2),))
        large = snapshot(nested)
        self.assertGreater(large.size, small.size + 800)
        with patch.object(module_c, "SIGNATURE_BYTES", large.size - 1):
            self.assertIsNone(snapshot(nested))
        with patch.object(module_c, "SIGNATURE_BYTES", large.size):
            self.assertEqual(snapshot(nested).size, large.size)
        self.assertIsNone(snapshot(Ty("fn", args=(object(),))))

    def test_unpublished_edits_and_reduced_budget(self):
        before = self.compare(0)
        held = self.store.keep_lowered.c
        for result in (SLICE, BOX):
            with self.assertRaisesRegex(RuntimeError, "failed emission"):
                self.request(result=result, fail=True)
            self.assertIs(self.store.keep_lowered.c, held)
        self.assertEqual(self.compare(4), before)
        with patch.object(module_c, "SIGNATURE_BYTES", held.signature_types.size - 1):
            self.compare(0)
            self.assertIsNone(self.store.keep_lowered.c.signature_types)
