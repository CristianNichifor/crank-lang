"""Exact executed-instruction counts from the Wasm block-counter profile."""
import base64
from fractions import Fraction
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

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


class SimdDecodingTests(unittest.TestCase):
    def test_candidate_profiler_imports_with_an_older_compiler(self):
        # bench_changed measures both arms with the candidate profiler, but the
        # measured tree's compiler package is already imported at that point.
        # Model a base tree whose binary helpers exist but SIMD support does not.
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            for name in ('crank_lang/__init__.py', 'crank_lang/backends/__init__.py',
                         'crank_lang/backends/direct_wasm/__init__.py',
                         'crank_lang/backends/direct_wasm/wasm_binary.py'):
                destination = base / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / name, destination)
            script = """
import importlib.util, sys
sys.path.insert(0, sys.argv[1])
from crank_lang.backends.direct_wasm import wasm_binary
spec = importlib.util.spec_from_file_location('gate_profile', sys.argv[2])
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
assert gate.uleb is wasm_binary.uleb
assert gate._instruction(gate.Reader(b'\\x41\\x01'), 0) == ('const', 0x41, None)
try:
    gate._instruction(gate.Reader(b'\\xfd\\x11'), 0)
except ValueError as error:
    assert 'Unpriced SIMD instruction' in str(error)
else:
    raise AssertionError('unpriced SIMD instruction was counted')
"""
            done = subprocess.run([sys.executable, '-I', '-c', script, str(base), profile.__file__],
                                  capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_instruction_boundaries(self):
        # The decoder consumes the entire subopcode and every immediate, so
        # the following scalar opcode is read without losing synchronization.
        cases = (
            (0x00, b'\x04\x80\x01'),             # v128.load with offset 128
            (0x0b, b'\x40\x02\x81\x01'),        # v128.store, memory index 2
            (0x0c, bytes(range(16))),          # v128.const
            (0x0d, bytes(range(16, 32))),      # i8x16.shuffle
            (0x11, b''),                       # i32x4.splat
            (0x15, b'\x0f'),                  # i8x16.extract_lane_s
            (0x1a, b'\x07'),                  # i16x8.replace_lane
            (0x1c, b'\x03'),                  # i32x4.replace_lane
            (0x1d, b'\x01'),                  # i64x2.extract_lane
            (0x20, b'\x03'),                  # f32x4.replace_lane
            (0x21, b'\x01'),                  # f64x2.extract_lane
            (0x54, b'\x00\x00\x0f'),          # v128.load8_lane
            (0x5b, b'\x03\x00\x01'),          # v128.store64_lane
            (0x5c, b'\x02\x00'),              # v128.load32_zero
            (0xae, b''),                       # i32x4.add
            (0xff, b''),                       # f64x2.convert_low_i32x4_u
        )
        for opcode, immediate in cases:
            with self.subTest(opcode=hex(opcode)):
                instruction = uleb(opcode) + immediate
                reader = profile.Reader(instruction + b'\x41\x01')
                self.assertEqual(profile.decode_simd(reader), opcode)
                self.assertEqual(reader.position, len(instruction))
                self.assertEqual(profile._instruction(reader, 0), ('const', 0x41, None))
        # A padded but width-valid u32 LEB is also legal.
        self.assertEqual(profile.decode_simd(profile.Reader(b'\x91\x00')), 0x11)

    def test_malformed_and_unsupported_instructions(self):
        cases = (
            (b'', 'Truncated'),
            (b'\x80', 'Truncated'),
            (b'\x80' * 5 + b'\x00', 'Overlong'),
            (b'\x80' * 4 + b'\x10', 'exceeds 32 bits'),
            (b'\x0c' + bytes(15), 'Truncated'),
            (b'\x0d' + bytes(15), 'Truncated'),
            (b'\x0d' + bytes(15) + b'\x20', 'shuffle index'),
            (b'\x1b', 'Truncated'),
            (b'\x1b\x04', 'lane index'),
            (b'\x54\x00\x00', 'Truncated'),
            (b'\x5b\x03\x00\x02', 'lane index'),
            (b'\x00\x40', 'Truncated'),       # missing memory index
            (b'\x00\x00\x80', 'Truncated'), # unterminated offset
            (b'\x00\x05\x00', 'alignment flags'),
            (b'\x00\x80\x01\x00', 'alignment flags'),
            (b'\x00\x00' + b'\x80' * 9 + b'\x02', 'exceeds 64 bits'),
            (uleb(0x9a), 'Unsupported 0xfd SIMD instruction'),
            (uleb(0xff + 1), 'Unsupported 0xfd SIMD instruction'),  # relaxed SIMD
            (uleb(0xffffffff), 'Unsupported 0xfd SIMD instruction'),
        )
        for binary, error in cases:
            with self.subTest(binary=binary.hex()):
                with self.assertRaisesRegex(ValueError, error):
                    profile.decode_simd(profile.Reader(binary))

    @unittest.skipUnless(NODE, 'Node is not installed')
    def test_standard_opcode_coverage_matches_the_engine(self):
        binaries, decoded = [], []
        for opcode in range(0x100):
            # Unreachable code still requires valid opcodes and immediates,
            # but the engine accepts polymorphic stack operand types there.
            if opcode <= 0x0b or opcode in (0x5c, 0x5d):
                immediate = bytes(2)
            elif opcode in (0x0c, 0x0d):
                immediate = bytes(16)
            elif 0x15 <= opcode <= 0x22:
                immediate = bytes(1)
            elif 0x54 <= opcode <= 0x5b:
                immediate = bytes(3)
            else:
                immediate = b''
            instruction = uleb(opcode) + immediate
            module = Module()
            module.declare_memory(1)
            index = module.declare_function((), None)
            module.define_function(index, (), OP['unreachable'] + b'\xfd' + instruction + OP['unreachable'])
            binaries.append(base64.b64encode(module.encode()).decode('ascii'))
            reader = profile.Reader(instruction)
            try:
                decoded.append(profile.decode_simd(reader) == opcode and reader.position == len(instruction))
            except ValueError:
                decoded.append(False)
        done = subprocess.run([NODE, '-e', '''
const modules = JSON.parse(require('fs').readFileSync(0, 'utf8'));
console.log(JSON.stringify(modules.map(binary => WebAssembly.validate(Buffer.from(binary, 'base64')))));
'''], input=json.dumps(binaries), capture_output=True, text=True, timeout=30, check=True)
        validated = json.loads(done.stdout)
        for opcode, (ours, engine) in enumerate(zip(decoded, validated, strict=True)):
            with self.subTest(opcode=hex(opcode)):
                self.assertEqual(ours, engine)

    def test_signed_extracts_decode_but_scalar_model_rejects_them(self):
        for opcode, lanes in ((0x15, 16), (0x18, 8)):
            with self.subTest(opcode=hex(opcode)):
                encoded = uleb(opcode) + bytes([lanes - 1])
                reader = profile.Reader(encoded + OP['drop'])
                self.assertEqual(profile.decode_simd(reader), opcode)
                self.assertEqual(reader.position, len(encoded))
                with self.assertRaisesRegex(ValueError, 'lane index'):
                    profile.decode_simd(profile.Reader(uleb(opcode) + bytes([lanes])))
                # Isolate each opcode so a preceding v128.load cannot mask
                # its rejection by the scalar model.
                module = Module()
                index = module.declare_function((), None)
                module.define_function(index, (), OP['unreachable'] + b'\xfd' + encoded + OP['drop'])
                with self.assertRaisesRegex(ValueError, f'Unpriced SIMD instruction 0xfd {opcode:#x}'):
                    profile.instrument(module.encode(), simd_model=None)

    def test_counting_rejects_unpriced_simd_even_in_dead_code(self):
        vector = b'\xfd\x0c' + bytes(16)
        for prefix in (b'', OP['return']):
            with self.subTest(dead=bool(prefix)):
                module = Module()
                index = module.declare_function((), None)
                module.define_function(index, (), prefix + vector + OP['drop'])
                with patch.dict(profile.OP_WEIGHTS, clear=True):
                    with self.assertRaisesRegex(ValueError, 'Unpriced SIMD instruction'):
                        profile.instrument(module.encode(), simd_model=None)

    def test_counting_requires_an_explicit_weight_for_each_simd_instruction(self):
        vector = b'\xfd\x0c' + bytes(16)
        add = b'\xfd' + uleb(0xae)
        module = Module()
        index = module.declare_function((), None)
        module.define_function(index, (), vector + vector + add + OP['drop'])
        binary = module.encode()
        # Synthetic weights used only to test pricing and classification, never
        # added to the production cost model.
        with patch.dict(profile.OP_WEIGHTS, {(0xfd, 0x0c): 2}, clear=True):
            with self.assertRaisesRegex(ValueError, 'Unpriced SIMD instruction 0xfd 0xae'):
                profile.instrument(binary, simd_model=None)
            with patch.dict(profile.OP_WEIGHTS, {(0xfd, 0xae): 3}):
                _, blocks, _ = profile.instrument(binary, simd_model=None)
        self.assertEqual(blocks[0]['classes'], {'const': 2, 'arithmetic': 1, 'other': 1})
        self.assertEqual(blocks[0]['op_weight'], 2 * (2 - 1) + (3 - 1))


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
        broken.define_function(index, (), b'\xfd' + uleb(0x9a))
        with self.assertRaisesRegex(ValueError, 'Unsupported 0xfd SIMD instruction'):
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
