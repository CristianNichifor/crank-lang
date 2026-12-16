"""Exact executed-instruction counts from the Wasm block-counter profile."""
from fractions import Fraction
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.backends.direct_wasm.wasm_binary import (Module, OP, BLOCK_VOID, call, const, global_get, global_set, local_get,
                         local_set, memory_copy, memory_fill, memory_op, uleb)
from tools.profiling import wasm_instruction_profile as profile
from test_borrowing_workload import SOURCE, expected_digest

NODE = shutil.which('node')
CLANG = shutil.which('clang')


def counting_module():
    """work(n) runs n loop rounds; helper(x) returns x - 1."""
    module = Module()
    module.declare_memory(1, 1, export='memory')
    stack = module.declare_global('i32', 1024)
    helper = module.declare_function(('i64',), 'i64')
    module.define_function(helper, (), local_get(0) + const(1, 'i64') + OP['i64.sub'])
    work = module.declare_function(('i64',), 'i64', export='work')
    code = global_get(stack) + const(16, 'i32') + OP['i32.sub'] + global_set(stack)
    code += OP['block'] + BLOCK_VOID + OP['loop'] + BLOCK_VOID
    code += local_get(0) + OP['i64.eqz'] + OP['br_if'] + uleb(1)
    code += const(0, 'i32') + const(0, 'i32') + memory_op('i32.load') + memory_op('i32.store')
    code += const(64, 'i32') + const(0, 'i32') + const(8, 'i32') + memory_copy()
    code += const(128, 'i32') + const(0, 'i32') + const(5, 'i32') + memory_fill()
    code += local_get(0) + const(0, 'i64') + OP['i64.lt_s'] + OP['if'] + BLOCK_VOID + OP['unreachable'] + OP['end']
    code += local_get(0) + call(helper) + local_set(0)
    code += OP['br'] + uleb(0) + OP['end'] + OP['end']
    code += global_get(stack) + const(16, 'i32') + OP['i32.add'] + global_set(stack)
    module.define_function(work, (), code + const(7, 'i64'))
    return module.encode(), {helper: 'helper', work: 'work'}, stack


class OpWeightTests(unittest.TestCase):
    def test_blocks_carry_the_extra_cost_of_dear_instructions(self):
        module = Module()
        work = module.declare_function(('i64', 'f64'), 'i64', export='work')
        code = local_get(1) + OP['f64.sqrt'] + local_get(1) + OP['f64.div'] + OP['drop']
        code += local_get(0) + const(3, 'i64') + OP['i64.rem_u'] + const(7, 'i64') + OP['i64.add']
        code += OP['i32.wrap_i64'] + const(5, 'i32') + OP['i32.div_s'] + OP['i64.extend_i32_s']
        module.define_function(work, (), code)
        _, blocks, _ = profile.instrument(module.encode())
        self.assertEqual(sum(block['op_weight'] for block in blocks), 7 + 7 + 19 + 11)
        self.assertEqual(sum(sum(block['classes'].values()) for block in blocks), 14)


@unittest.skipUnless(NODE, 'Node is not installed')
class InstructionProfileTests(unittest.TestCase):
    def test_counts_every_class_exactly_per_round(self):
        binary, names, stack = counting_module()
        low, high = profile.run(binary, 'work', (3, 10), stack_global=stack, names=names)
        self.assertEqual((low['value'], high['value']), ('7', '7'))
        rows = {row['name']: row for row in profile.per_iteration(low, high).values()}
        expected = {'local': 4, 'compare': 2, 'control': 2, 'const': 9, 'load': 1, 'store': 1,
                    'memory_copy': 1, 'memory_fill': 1, 'trap_guard': 1, 'call': 1, 'copy_bytes': 8,
                    'fill_bytes': 5, 'total': 23}
        for name in (*profile.CLASSES, 'copy_bytes', 'fill_bytes', 'total', 'entries'):
            with self.subTest(function='work', name=name):
                self.assertEqual(rows['work'][name], Fraction(expected.get(name, 0)))
        self.assertEqual({name: rows['helper'][name] for name in ('entries', 'local', 'const', 'arithmetic', 'total')},
                         {'entries': 1, 'local': 1, 'const': 1, 'arithmetic': 1, 'total': 3})
        self.assertEqual(rows['work']['op_weight'], 0)
        # Setup and teardown cancel in the difference but are attributed in one call.
        classes = high['functions'][max(names)]['classes']
        self.assertEqual((classes['frame_setup'], classes['sp_get'], classes['sp_set']), (4, 1, 1))
        self.assertEqual(high['functions'][max(names)]['copy_bytes'], 80)
        self.assertEqual(high['functions'][max(names)]['fill_bytes'], 50)
        self.assertEqual(profile.totals(profile.per_iteration(low, high))['total'], 26)

    def test_memory_init_and_data_drop_are_read_whole(self):
        reader = profile.Reader(b'\xfc\x08\x03\x00\xfc\x09\x03\x41\x01')
        self.assertEqual(profile._instruction(reader, 0), ('other', (0xfc, 8), None))
        self.assertEqual(profile._instruction(reader, 0), ('other', (0xfc, 9), None))
        self.assertEqual(profile._instruction(reader, 0), ('const', 0x41, None))

    def test_dead_code_and_unknown_opcodes(self):
        module = Module()
        index = module.declare_function((), 'i32', export='f')
        module.define_function(index, (), const(1, 'i32') + OP['return'] + const(2, 'i32') + OP['drop'] + const(3, 'i32'))
        (only,) = profile.run(module.encode(), 'f', (0,))
        self.assertEqual(only['functions'][index]['classes'], {'const': 1, 'control': 1})
        broken = Module()
        index = broken.declare_function((), None)
        broken.define_function(index, (), b'\xfd\x0c')
        with self.assertRaisesRegex(ValueError, 'Unsupported Wasm opcode 0xfd'):
            profile.instrument(broken.encode())
        with self.assertRaisesRegex(ValueError, 'increasing rounds'):
            profile.per_iteration(only, only)

    def test_main_run_counts_the_whole_run_with_stdin(self):
        # uni_run reads up to 16 bytes, writes them back and returns 3.
        module = Module()
        read = module.import_function('env', 'read', ('i32', 'i32'), 'i32')
        write = module.import_function('env', 'write_bytes', ('i32', 'i32'), 'i32')
        module.declare_memory(1, 1, export='memory')
        run = module.declare_function((), 'i32', export='uni_run')
        code = const(0, 'i32') + const(16, 'i32') + call(read) + local_set(0)
        code += const(0, 'i32') + local_get(0) + call(write) + OP['drop'] + const(3, 'i32')
        module.define_function(run, ('i32',), code)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'module.wasm'
            path.write_bytes(module.encode())
            counted = profile.count(path, b'hello')
            with self.assertRaisesRegex(ValueError, 'no program arguments'):
                profile.count(path, b'', ('x',))
        self.assertEqual((counted['status'], counted['stdout'], counted['consumed']), (3, b'hello', 5))
        self.assertEqual(counted['instructions'], 9)
        (row,) = counted['rows'].values()
        self.assertEqual((row['entries'], row['const'], row['call'], row['local']), (1, 4, 2, 2))

    def test_main_run_of_a_direct_program_echoes_its_input(self):
        counted = profile.count(Path(__file__).resolve().parents[1] / 'examples/utf8-echo.crk', 'é ok\n'.encode())
        self.assertEqual((counted['status'], counted['stdout']), (0, 'é ok\n'.encode()))
        self.assertGreater(counted['instructions'], 0)
        self.assertEqual(counted['instructions'], profile.totals(counted['rows'])['total'])

    def test_borrowing_direct_profile_matches_the_oracle(self):
        result = profile.profile_source(SOURCE, 'verify', 0, 64, ('direct',), v8=True)['direct']
        self.assertEqual(result['values'], [str(expected_digest(0)), str(expected_digest(64))])
        rows = {row['name']: row for row in result['rows'].values()}
        # fold is a loop-free leaf and bytes_digest a small loop called from a
        # loop; both are expanded into their callers and removed.
        self.assertNotIn('bytes_digest', rows)
        self.assertNotIn('fold', rows)
        totals = profile.totals(result['rows'])
        self.assertLessEqual(totals['memory_copy'], 4)
        self.assertEqual(totals['total'], sum(totals[name] for name in profile.CLASSES))
        v8 = result['v8']
        self.assertEqual(set(v8), {'turbofan', 'budget_caps', 'callers', 'totals'})
        self.assertEqual(set(v8['totals']), {'inlined', 'no_budget', 'cold'})

    @unittest.skipUnless(CLANG, 'Clang is not installed')
    def test_borrowing_clang_profile_matches_the_oracle(self):
        result = profile.profile_source(SOURCE, 'verify', 0, 64, ('clang',))['clang']
        self.assertEqual(result['values'], [str(expected_digest(0)), str(expected_digest(64))])
        self.assertGreater(profile.totals(result['rows'])['total'], 0)


if __name__ == '__main__':
    unittest.main()
