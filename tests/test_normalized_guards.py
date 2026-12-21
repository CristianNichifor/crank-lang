"""A true range guard can discharge a check without changing its own execution."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
from crank_lang.backends.direct_wasm.wasm_binary import OP
from crank_lang.backends.direct_wasm.wasm_code import decode
from tools.checks.conformance import checked
from test_native_bounds_facts import function_bodies


FIXTURE = Path(__file__).parent / 'pass' / 'normalized-guards.crk'
PROVEN = ('swapped', 'negated', 'nested')
CHECKED = ('boundary', 'different', 'either', 'changed')


def direct_checks(ir, names):
    generate = MemoryEmitter.generate
    checks = {}

    def counted(emitter):
        code = generate(emitter)
        if emitter.fn.value in names:
            checks[emitter.fn.value] = sum(op == OP['i64.ge_u'][0] for op, _, _ in decode(code))
        return code

    with patch.object(MemoryEmitter, 'generate', counted):
        DirectWasmBackend(ir).generate()
    return checks


class NormalizedGuardsTests(unittest.TestCase):
    def test_native_reads_are_checked_only_without_a_sufficient_guard(self):
        emitted, _ = CBackend(checked(FIXTURE)).generate()
        bodies = function_bodies(emitted, PROVEN + CHECKED)
        for name in PROVEN + CHECKED:
            with self.subTest(name=name):
                self.assertEqual(bodies[name].count('uni_index('), int(name in CHECKED))

    def test_direct_reads_keep_the_expected_number_of_checks(self):
        checks = direct_checks(checked(FIXTURE), PROVEN + CHECKED)
        # The comparison in the original guard remains, even if the
        # element check (another unsigned >= comparison) disappears.
        guards = {'negated', 'either', 'changed'}
        self.assertEqual(checks, {name: int(name in guards) + int(name in CHECKED)
                                  for name in PROVEN + CHECKED})

    def test_literal_subtrees_and_total_addition_budget(self):
        cases = {
            'right_nested': ('i + (0 + 1)', False),
            'balanced': ('(0 + 1) + (i + 0)', False),
            'eight': ('((0 + 0) + (0 + 1)) + ((0 + i) + (0 + (0 + 0)))', False),
            'nine': ('((0 + 0) + (0 + 1)) + ((0 + i) + (0 + (0 + (0 + 0))))', True),
            'two_indexes': ('(i + 1) + (0 + i)', True),
            'too_weak': ('i + (0 + 0)', True),
        }
        source = ''.join(f"""fn {name}(data: []u8, i: usize) -> u8 {{
    while {expr} < data.len {{ return data[i + 1] }}
    return 0
}}

""" for name, (expr, _) in cases.items())
        calls = ', '.join(f'{name}(view("AB"), 0)' for name in cases)
        with TemporaryDirectory() as folder:
            path = Path(folder, 'offset.crk')
            path.write_text(source + f'fn main() {{ print({calls}) }}\n')
            ir = checked(path)
        bodies = function_bodies(CBackend(ir).generate()[0], cases)
        checks = direct_checks(ir, cases)
        for name, (_, retained) in cases.items():
            with self.subTest(name=name):
                self.assertEqual(bodies[name].count('uni_index('), int(retained))
                self.assertEqual(checks[name], int(retained))

    def test_only_stable_length_snapshots_prove_two_slice_loops(self):
        fixture = FIXTURE.with_name('stable-length-guards.crk')
        program = fixture.read_text().split('test "')[0]
        mutations = {
            'different_slice': (
                'let count = source.len', 'let other = source[0..1]\n    let count = other.len'),
            'changed_scalar': (
                'let count = source.len', 'mut count = source.len\n    count = 1'),
            'changed_slice': (
                'mut i: usize = 0', 'into = into[0..1]\n    mut i: usize = 0'),
        }
        original = MemoryEmitter.index_trap
        checks = []

        def record(emitter, node):
            if emitter.fn.value == 'copy_checked':
                checks.append(node)
            return original(emitter, node)

        with TemporaryDirectory() as folder, patch.object(MemoryEmitter, 'index_trap', record):
            for name in ('stable', *mutations):
                with self.subTest(name=name):
                    path = Path(folder, name + '.crk')
                    text = program
                    if name in mutations:
                        text = text.replace(*mutations[name], 1)
                        if name != 'changed_slice':
                            text = text.replace('[4]u8 { 0, 0, 0, 0 }', '[3]u8 { 0, 0, 0 }')
                    path.write_text(text)
                    ir = checked(path)
                    checks.clear()
                    DirectWasmBackend(ir).generate()
                    emitted, _ = CBackend(ir).generate()
                    body = function_bodies(emitted, ('copy_checked',))['copy_checked']
                    self.assertEqual(len(checks), int(name != 'stable'))
                    self.assertEqual(body.count('uni_index('), int(name != 'stable'))
