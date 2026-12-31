"""In-memory checks for the opt-in compact call record experiment."""
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm, wasm_code, wasm_tidy
from crank_lang.backends.shared.wasm_binary import Module, OP, call, const, local_get
from tools.profiling import wasm_pruning_profile as trial
from tools.profiling.wasm_rewrite_profile import observe
from test_wasm_branch_hints import IF, define, hints
from test_wasm_rewrite_profile import frame


class CompactCalls(unittest.TestCase):
    def setUp(self):
        cache = patch.object(wasm_code, '_DECODED', {})
        cache.start()
        self.addCleanup(cache.stop)

    def test_paired_trial_after_eviction_preserves_hint_bytes_and_debug_names(self):
        def emit():
            frame()
            module = Module()
            for _ in range(128):
                define(module)
            target = define(module, const(1, 'i32'), 'i32')
            caller = module.declare_function((), None, export='entry')
            # Fake call bytes in a float must not be remapped. Both real
            # calls narrow by one byte and move the following if.
            prefix = b'\x44' + call(0) + IF + bytes(3) + OP['drop']
            code = prefix + (call(target) + IF) * 2
            wasm_code._instructions(code)
            module.define_function(caller, ('i32',) * 128, code)
            module.set_debug_data({caller: 'entry'}, places={caller: 'a.crk:1:1'})
            for value in range(8):
                wasm_code._instructions(const(20 + value, 'i32'))
            self.assertNotIn(code, wasm_code._DECODED)
            mapping = module.remove_functions(range(1))
            self.assertLessEqual(len(wasm_code._DECODED), 8)
            module.failure_status_functions = {mapping[target]}
            binary = module.encode()
            self.assertEqual(hints(binary), bytes.fromhex('01 8001 02 10 0100 15 0100'))
            return binary

        result = observe(emit, compare_pruning=True)
        candidate = result['compact_pruning']
        counts = candidate['counts']
        self.assertEqual(counts['definitions'], 130)
        self.assertEqual(counts['calls'], 2)
        self.assertEqual(counts['reused'], 1)
        self.assertEqual(counts['fallback'], 128)
        self.assertEqual(counts['reused_rows'], 8)
        self.assertEqual(result['passes']['function_removal']['scalar_rows'] -
                         candidate['function_removal']['scalar_rows'], 8)

    def test_plain_tidy_handoff_tracks_final_widths_and_skips_the_walk(self):
        def emit():
            frame()
            module = Module()
            for _ in range(128):
                define(module)
            target = define(module, const(1, 'i32'), 'i32')
            caller = module.declare_function((), None, export='entry')
            # The first local shrinks in tidy, then the call shrinks in
            # removal. The i32.const payload looks like a call opcode.
            prefix = const(16, 'i32') + IF
            code = prefix + local_get(128) + IF + call(target) + IF
            code, slots = direct_wasm.tidy(code, 0, 0, ('i32',) * 129, module.function_arity)
            self.assertEqual(code, prefix + local_get(0) + IF + call(target) + IF)
            self.assertNotIn(code, wasm_code._DECODED)
            module.define_function(caller, slots, code)
            mapping = module.remove_functions({0})
            module.failure_status_functions = {mapping[target]}
            binary = module.encode()
            self.assertEqual(hints(binary), bytes.fromhex('01 8001 01 0f 0100'))
            return binary

        result = observe(emit, compare_pruning=True)
        candidate = result['compact_pruning']
        counts = candidate['counts']
        self.assertEqual(counts.get('available', 0), 0)
        self.assertEqual(counts['tidy_matches'], 1)
        self.assertEqual(counts['calls'], 1)
        self.assertEqual(counts['reused'], 1)
        self.assertEqual(counts['reused_rows'], 9)
        self.assertEqual(result['passes']['function_removal']['scalar_rows'] -
                         candidate['function_removal']['scalar_rows'], 9)

    def test_tidy_handoff_requires_exact_code_without_lines_and_complete_calls(self):
        for case in ('changed', 'lines', 'budget', 'complete'):
            with (self.subTest(case=case), patch.object(trial, 'MAX_CALLS', 1 if case == 'budget' else 2),
                  trial.compact_calls() as counts):
                module = Module()
                dead = define(module)
                caller = module.declare_function((), None)
                code, slots = direct_wasm.tidy(call(dead) * 2, 0, 0, (), module.function_arity)
                wasm_code._DECODED.clear()
                lines = [(0, 'a', 1)] if case == 'lines' else ()
                module.define_function(caller, slots, code + b'\x01' if case == 'changed' else code, lines)
                with self.assertRaisesRegex(ValueError, 'Function 1 calls removed function 0'):
                    module.remove_functions({dead})
                self.assertEqual(counts['reused'], int(case == 'complete'))
                self.assertEqual(counts['fallback'], int(case != 'complete'))
                self.assertEqual(counts['over_budget'], int(case == 'budget'))

    def test_lines_rejections_and_replaced_code_walk_structurally(self):
        def emit():
            module = Module()
            dead = define(module)
            target = define(module, const(1, 'i32'), 'i32')
            vector = b'\xfd\x0c' + bytes(16) + OP['drop']
            with self.assertRaises(wasm_code.Unsupported):
                wasm_code.decode(vector)
            define(module, vector)
            code = call(target) + IF
            wasm_code._instructions(code)
            replaced = define(module, code)
            module._bodies[replaced] = b'\x00' + b'\x01' * 5 + OP['end']
            index = module.declare_function((), None)
            module.define_function(index, (), code, lines=[(0, 'a', 1), (2, 'a', 2)])
            module.remove_functions({dead})
            module.failure_status_functions = {0}
            return module.encode()

        control = emit()
        wasm_code._DECODED.clear()
        with trial.compact_calls() as counts:
            self.assertEqual(emit(), control)
        self.assertEqual(counts['fallback'], 4)
        self.assertEqual(counts['rejected'], 1)
        self.assertEqual(counts['with_lines'], 1)
        self.assertEqual(counts['reused'], 0)

    def test_call_free_record_and_repeated_removal(self):
        def emit():
            module = Module()
            wasm_code._instructions(b'')
            for _ in range(3):
                define(module)
            code = call(2) + call(2)
            wasm_code._instructions(code)
            define(module, code)
            module.remove_functions({0})
            module.remove_functions({0})
            return module.encode()

        control = emit()
        with trial.compact_calls() as counts:
            self.assertEqual(emit(), control)
        self.assertEqual(counts['reused'], 3)
        self.assertEqual(counts['fallback'], 2)

    def test_budget_falls_back_without_partial_records_or_hidden_dead_calls(self):
        code = call(0) * 2
        for calls, bodies in ((1, 10), (2, 0), (2, 1)):
            with (self.subTest(calls=calls, bodies=bodies),
                  patch.object(trial, 'MAX_CALLS', calls), patch.object(trial, 'MAX_BODIES', bodies),
                  trial.compact_calls() as counts):
                module = Module()
                dead = define(module)
                wasm_code._instructions(code)
                define(module, code)
                with self.assertRaisesRegex(ValueError, 'Function 1 calls removed function 0'):
                    module.remove_functions({dead})
                self.assertEqual(counts['reused'], int(calls == 2 and bodies == 1))
                self.assertEqual(counts['over_budget'], 1 - counts['reused'])

    def test_restore_bindings_and_reject_mismatch(self):
        saved = Module.define_function, Module._pruning_parts, wasm_tidy._encode_locals
        with self.assertRaisesRegex(ValueError, 'changed the emitted'):
            outputs = iter((b'a', b'a', b'b'))
            observe(lambda: frame() + next(outputs), compare_pruning=True)
        self.assertEqual((Module.define_function, Module._pruning_parts, wasm_tidy._encode_locals), saved)
