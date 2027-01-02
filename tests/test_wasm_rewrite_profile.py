"""Synthetic pass/decoder work counts. No external tools or project builds."""
from collections import Counter
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import body_verify, direct_wasm, direct_wasm_memory, wasm_code, wasm_inline, wasm_temps
from crank_lang.backends.shared.wasm_binary import Module, call, const, local_get, local_set
from tools.bench import profile_wasm_applications as profile, wasm_budgets
from tools.profiling.wasm_rewrite_profile import observe
from test_wasm_frame_cells import TAKE, LEAVE, SINK, load, store


def frame(trap_reports=False):
    code = TAKE + store(4, 7) + load(4) + SINK + LEAVE
    result, _ = direct_wasm._rewritten(code, 2, lambda _: (2, 0), repeated=None if trap_reports else False)
    return result


class RewriteProfile(unittest.TestCase):
    def test_pruned_inline_bodies_skip_rewrites_without_changing_module_bytes(self):
        def emit(*, audit=False, lines=False, dwarf=None):
            backend = direct_wasm.DirectWasmBackend.__new__(direct_wasm.DirectWasmBackend)
            backend.audit_ir, backend.line_table, backend.dwarf_slots = audit, lines, dwarf
            module = backend.module = Module()
            functions = {}
            for code in (const(7, 'i32') + SINK, call(0), call(1), call(0)):
                index = module.declare_function((), None)
                functions[index] = wasm_inline.Function((), None, (), code)
            module.export_function('entry', 2)
            module.table_slot(3)
            _, dead = wasm_inline.inline_calls(functions, {2, *module.table_functions()})
            self.assertEqual(dead, {0, 1})
            for index, function in backend._rewrite_targets(functions, dead):
                code, cells = direct_wasm._rewritten(function.code, len(function.locals), module.function_arity)
                module.define_function(index, tuple(function.locals) + cells, code)
            self.assertEqual(list(module._bodies), [0, 1, 2, 3])
            module.remove_functions(dead)
            self.assertEqual(module.table_functions(), (1,))
            return module.encode()

        ordinary = observe(emit)
        self.assertEqual(ordinary['passes']['forward_frame_cells']['calls'], 2)
        for settings in ({'audit': True}, {'lines': True}, {'dwarf': {}}):
            with self.subTest(settings=settings):
                full = observe(lambda: emit(**settings))
                self.assertEqual(full['passes']['forward_frame_cells']['calls'], 4)
                self.assertEqual(full['sha256'], ordinary['sha256'])
                self.assertGreater(full['totals']['input_bytes'], ordinary['totals']['input_bytes'])

    def test_exact_handoffs_per_pass_and_cache_isolation(self):
        cache = wasm_code._DECODED.copy()
        result = observe(frame)
        self.assertEqual(wasm_code._DECODED, cache)
        passes = result['passes']
        self.assertEqual(result['totals'], sum((Counter(row) for row in passes.values()), Counter()))
        self.assertEqual(passes['forward_frame_cells']['scalar_decodes'], 1)
        self.assertEqual(passes['forward_frame_cells']['handoffs'], 1)
        self.assertEqual(passes['promote_frame_cells']['row_hits'], 1)
        self.assertEqual(passes['promote_frame_cells']['handoffs'], 1)
        self.assertEqual(result['totals']['changed'], 2)
        self.assertEqual(result['totals']['scalar_decodes'], 1)
        self.assertEqual(result['module_bytes'], len(frame()))

    def test_scalar_rejection_and_structural_walk_are_independent(self):
        def emit():
            result = frame()
            code = b'\xfd\x0c' + bytes(16)
            for _ in range(2):
                wasm_code.decode_structure(code)
            wasm_code.decode(result)
            return result

        other = observe(emit)['passes']['other']
        self.assertEqual(other['scalar_rejections'], 1)
        self.assertEqual(other['rejection_hits'], 1)
        self.assertEqual(other['structural_decodes'], 2)
        self.assertEqual(other['structural_rows'], 2)
        self.assertEqual(other['copied_rows'], 2)
        self.assertEqual(other['repeat_decodes'], 1)
        self.assertEqual(other['repeat_rows'], 1)

    def test_inlining_removal_verification_and_nested_branch_hints_have_separate_counts(self):
        def emit(reuse=True):
            frame()
            fn = wasm_inline.Function(('i32',), None, (), local_get(0) + SINK)
            wasm_inline.inline_calls({0: fn}, {0})
            module = Module()
            for result, body in ((None, b''), ('i32', const(12, 'i32')), (None, call(1) + b'\x04\x40\x0b')):
                module.define_function(module.declare_function((), result), (), body)
            module.remove_functions({0})
            if not reuse:
                module._hint_sites.clear()
            module.failure_status_functions = {0}
            binary = module.encode()
            backend = SimpleNamespace(module=module, functions={}, ir=SimpleNamespace(functions={}))
            body_verify.wasm_module('assembly', backend)
            return binary

        result = observe(emit)
        passes = result['passes']
        self.assertEqual(passes['inlining'], {'visits': 1, 'handoffs': 0})
        self.assertEqual(passes['inline_bodies']['scalar_rows'], 2)
        self.assertNotIn('inline_fragments', passes)
        self.assertEqual(passes['function_removal']['scalar_rows'], 4)
        # Without the second hint walk, verification is the first consumer
        # of the three-row body with call 1 remapped to call 0.
        self.assertEqual(passes['branch_hints'], {'visits': 1, 'handoffs': 0})
        self.assertEqual(passes['body_verification']['scalar_rows'], 3)
        self.assertEqual(passes['body_verification']['cached_rows'], 1)
        control = observe(lambda: emit(False))
        self.assertEqual(result['sha256'], control['sha256'])
        self.assertEqual(control['passes']['branch_hints']['scalar_rows'], 3)
        self.assertEqual(control['passes']['branch_hints']['cached_rows'], 1)
        self.assertEqual(control['passes']['body_verification']['cached_rows'], 4)
        for group in ('module_encoding', 'module_verification'):
            self.assertEqual(passes[group], {'visits': 1, 'handoffs': 0})
        self.assertEqual(result['totals'], sum((Counter(row) for row in passes.values()), Counter()))

    def test_inline_fragments_reuse_rows_without_decoding_plain_or_unmarked_debug_sites(self):
        def emit(debug):
            frame()
            leaf = wasm_inline.Function(('i32',), None, (), local_get(0) + SINK)
            site = const(43, 'i32') + call(0)
            caller = wasm_inline.Function((), None, (), site * 2)
            wasm_inline.inline_calls({0: leaf, 1: caller}, {1}, debug=debug)
            self.assertEqual(caller.code, (const(43, 'i32') + SINK) * 2)
            return caller.code

        for debug in (None, object()):
            with self.subTest(debug=bool(debug)):
                passes = observe(lambda: emit(debug))['passes']
                bodies = passes['inline_bodies']
                self.assertEqual(bodies['scalar_decodes'], 2)
                self.assertEqual(bodies['scalar_rows'], 6)
                self.assertEqual(bodies['visits'], 3)  # includes the rewritten caller
                self.assertNotIn('inline_fragments', passes)
                self.assertEqual(passes['inlining'], {'visits': 1, 'handoffs': 0})

    def test_tail_comparator_is_neither_a_function_body_nor_an_expansion_fragment(self):
        from test_wasm_tail_equality import move

        def emit():
            frame()
            return move()[0].code

        passes = observe(emit)['passes']
        self.assertEqual(passes['inline_bodies']['scalar_decodes'], 2)
        self.assertEqual(passes['inline_tail_equality']['scalar_decodes'], 1)
        self.assertNotIn('inline_fragments', passes)

    def test_repeat_rows_count_only_fresh_decodes_after_eviction(self):
        def generate():
            for value in (11, 11, *range(12, 21), 11):
                wasm_code.decode(const(value, 'i32') + SINK)

        def emit():
            direct_wasm_memory.MemoryEmitter.generate()
            direct_wasm.join_temporaries(local_get(0) + local_set(1))
            return frame()

        with patch.object(direct_wasm_memory.MemoryEmitter, 'generate', generate):
            passes = observe(emit)['passes']
        memory = passes['memory_emission']
        self.assertEqual(memory['repeat_decodes'], 1)
        self.assertEqual(memory['repeat_rows'], 2)
        self.assertEqual(memory['cached_rows'], 2)
        self.assertEqual(memory['copied_rows'], 24)
        self.assertEqual(passes['join_temporaries']['scalar_rows'], 2)
        self.assertNotIn('copied_rows', passes['join_temporaries'])

    def test_only_lines_with_a_possible_join_get_a_second_walk(self):
        # A long run of non-copy writes, followed by one qualifying line.
        ordinary = local_get(0) + const(1, 'i32') + b'\x6a' + local_set(1)
        prefix = (b'\x02\x40' + ordinary + b'\x0b') * 24
        copy = local_get(2) + local_set(3) + local_get(3) + SINK

        def emit():
            frame()
            self.assertIs(direct_wasm.join_temporaries(prefix), prefix)
            result = direct_wasm.join_temporaries(prefix + copy)
            self.assertEqual(result, prefix + local_get(2) + SINK)
            return result

        with patch.object(wasm_temps, '_join_line', wraps=wasm_temps._join_line) as walk:
            passes = observe(emit)['passes']
        # The control and the instrumented run must each visit the final line only.
        self.assertEqual([call.args[1:3] for call in walk.call_args_list], [(144, 148)] * 2)
        joins = passes['join_temporaries']
        self.assertEqual(joins['scalar_rows'], 144 + 148)
        self.assertEqual(joins['copied_rows'], 148)
        self.assertNotIn('unchanged_copied_rows', joins)

    def test_mismatch_and_absent_passes_fail_closed(self):
        with self.assertRaisesRegex(ValueError, 'changed the emitted'):
            observe(iter((b'a', b'b')).__next__)
        with self.assertRaisesRegex(ValueError, 'No Direct Wasm'):
            observe(lambda: b'')

    def test_observers_restore_after_error(self):
        def bindings():
            return (wasm_code._DECODED, wasm_code._decode, wasm_code._copy_rows, direct_wasm.fold_offsets,
                    wasm_inline.inline_calls, wasm_inline._body, wasm_inline._instructions, wasm_inline.move_tail_equality)

        saved = bindings()
        events = iter((False, True))

        def emit():
            if next(events):
                raise RuntimeError('interrupted')
            return frame()

        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            observe(emit)
        for actual, expected in zip(bindings(), saved, strict=True):
            self.assertIs(actual, expected)

    def test_workflow_opt_in_and_both_build_modes(self):
        builds = []

        def fake_build(checker, folder, **options):
            traps = options['trap_reports']
            self.assertEqual(options['build_facts'], not traps)
            builds.append(traps)
            (Path(folder) / 'module.wasm').write_bytes(frame(traps))

        compiled = SimpleNamespace(printed_float_widths=())
        with (tempfile.TemporaryDirectory() as folder,
              patch.dict(os.environ, GITHUB_ACTIONS='true', GITHUB_EVENT_NAME='workflow_dispatch'),
              patch.object(sys, 'argv', ['profile', '--compiler-work', '--output-dir', folder]),
              patch.object(profile, 'measure', side_effect=AssertionError('unexpected guest run')),
              patch.object(wasm_budgets, '_compile_path_owned', return_value=(compiled, [], None)),
              patch.object(direct_wasm, 'build', fake_build)):
            profile.main()
            report = json.loads((Path(folder) / 'compiler-work.json').read_text())
        self.assertEqual(report['format'], 'crank.wasm-compiler-work.v1')
        self.assertEqual(list(report['workloads']), list(profile.PARENT_WORKLOADS))
        self.assertEqual(builds, ([False] * 3 + [True] * 3) * len(profile.PARENT_WORKLOADS))
        for modes in report['workloads'].values():
            for result in modes.values():
                self.assertEqual(result['compact_pruning']['totals'], result['totals'])
            self.assertIn('expand_small_bulk', modes['plain']['passes'])
            self.assertNotIn('expand_small_bulk', modes['trap_reports']['passes'])
        workflow = Path(__file__).resolve().parents[1] / '.github/workflows/wasm-application-evidence.yml'
        self.assertIn("if: github.event_name == 'workflow_dispatch' && inputs.compiler_work", workflow.read_text())
        self.assertIn('--compiler-work --output-dir', workflow.read_text())
