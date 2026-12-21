"""Independent checks for the opt-in simd-v1 cost model on real and synthetic guests."""
from collections import Counter
from pathlib import Path
import shutil
import struct
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_binary import BLOCK_VOID, Module, OP, const, local_get, uleb
from crank_lang.frontend.modules import compile_path
from tools.profiling import wasm_instruction_profile as profile


FIXTURE = Path(__file__).parent / 'fixtures/simd-direct-packed/main.crk'
MODEL = 'simd-v1'
# Enumerate the approved SIMD128 groups independently of the profiler and
# review table. Prices exceeding one are also exercised on separate paths.
PRICED = {
    0x00, *range(0x07, 0x0e), *range(0x0f, 0x23),  # memory, constants, shuffle, splats, lanes
    0x23, 0x24, 0x2d, 0x2e, 0x37, 0x38, 0x41, 0x42, 0x47, 0x48, 0x53, 0xd6, 0xd7,
    0x6e, 0x71, 0x8e, 0x91, 0x95, 0x9e, 0x9f, 0xa9, 0xae, 0xb1, 0xb5, 0xc9, 0xce, 0xd1, 0xd5,
    0xe0, *range(0xe3, 0xeb), 0xec, *range(0xef, 0xf7),
}


def isolated(instruction):
    """Polymorphic stack operands after return, with no preceding SIMD opcode."""
    module = Module()
    module.declare_memory(1)
    function = module.declare_function((), None)
    module.define_function(function, (), OP['return'] + b'\xfd' + instruction + OP['unreachable'])
    return module.encode()


def immediate_size(op):
    if op <= 0x0b or op in (0x5c, 0x5d):
        return 2
    if op in (0x0c, 0x0d):
        return 16
    if 0x15 <= op <= 0x22:
        return 1
    if 0x54 <= op <= 0x5b:
        return 3
    return 0


def select_costly_op():
    """Execute one selected root or division and return the last lane."""
    module = Module()
    module.uses_simd128 = True
    index = module.declare_function(('i64',), 'i64', export='pick')
    body = b''
    for i, sub in enumerate((0xe3, 0xef, 0xe7, 0xf3)):
        single = i % 2 == 0
        count, lane = (4, 'f32') if single else (2, 'f64')
        pack = struct.Struct('<4f' if single else '<2d').pack
        body += local_get(0) + const(i, 'i64') + OP['i64.eq'] + OP['if'] + BLOCK_VOID
        body += b'\xfd\x0c' + pack(*([0] * (count - 1)), 36)
        if i >= 2:
            body += b'\xfd\x0c' + pack(*([3] * count))
        body += b'\xfd' + uleb(sub) + (b'\xfd\x1f\x03' if single else b'\xfd\x21\x01')
        body += OP['i64.trunc_' + lane + '_u'] + OP['return'] + OP['end']
    module.define_function(index, (), body + const(0, 'i64'))
    return module.encode()


class PackedPriceTests(unittest.TestCase):
    def test_dead_instructions_use_exact_versioned_set(self):
        self.assertEqual(len(PRICED), 74)
        for sub in (*range(256), 0x100, 0x1e3, 0xffffffff):
            with self.subTest(op=hex(sub)):
                binary = isolated(uleb(sub) + bytes(immediate_size(sub)))
                with self.assertRaises(ValueError):
                    profile.instrument(binary, simd_model=None)
                if sub in PRICED:
                    _, blocks, _ = profile.instrument(binary, simd_model=MODEL)
                    self.assertFalse(any('simd' in b or b['op_weight'] for b in blocks))
                else:
                    with self.assertRaisesRegex(ValueError, 'Unpriced SIMD|Unsupported 0xfd SIMD'):
                        profile.instrument(binary, simd_model=MODEL)

    def test_malformed_operands_are_rejected_before_pricing(self):
        for encoded in (b'\x00\x05\x00', b'\x0d' + bytes(15) + b'\x20',
                        b'\x1f\x04', b'\x21\x02', b'\xe3\x81\x80\x80\x80\x00'):
            with self.subTest(encoded=encoded.hex()), self.assertRaises(ValueError):
                profile.instrument(isolated(encoded), simd_model=MODEL)
        # A padded legal encoding still names the *same* subopcode.
        profile.instrument(isolated(b'\xe3\x81\x00'), simd_model=MODEL)
        with self.assertRaisesRegex(ValueError, 'Unpriced SIMD'):
            profile.instrument(isolated(b'\xcd\x00'), simd_model=MODEL)

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_only_selected_operation_is_charged(self):
        cases = (0, 3, 4, 2, 1, 0)
        rows = profile.run(select_costly_op(), 'pick', cases, simd_model=MODEL)
        for i, record in zip(cases, rows, strict=True):
            with self.subTest(selector=i):
                self.assertEqual(int(record['value']), (6, 6, 12, 12, 0)[i])
                totals = profile.totals(profile.whole_run(record))
                # Four operations per branch test. A sqrt path adds five
                # instructions, a division adds six, and the fallback adds one.
                raw = 4 * min(i + 1, 4) + (5, 5, 6, 6, 1)[i]
                self.assertEqual(totals['total'], raw)
                self.assertEqual(totals['op_weight'], (23, 15, 23, 15, 0)[i])

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_compiled_arithmetic_prices_and_scalar_opcode_collisions(self):
        _, checker, errors, _ = compile_path(FIXTURE)
        self.assertEqual(errors, [])
        for integer, floating in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(integer=integer, floating=floating):
                binary, _ = DirectWasmBackend(checker, experimental_v128=integer,
                                              experimental_float_v128=floating).generate()
                record = profile.run_main(binary, simd_model=MODEL)
                self.assertEqual((record['status'], record['stdout']), (0, b''))
                counts = Counter()
                for fn in record['functions'].values():
                    counts.update(fn.get('simd', {}))
                # The fixture executes two integer shapes per width. The
                # subopcodes 0x91, 0x95 and 0x9f share numbers with expensive
                # scalar operations. All packed integer arithmetic costs one.
                for op in (0x71, 0x91, 0xb1, 0xd1, 0x95, 0xb5, 0xd5, 0x9e, 0x9f, 0x0d):
                    self.assertEqual(counts[op], 2 if integer else 0, hex(op))
                for op in (0xe3, 0xe7, 0xef, 0xf3):
                    self.assertEqual(counts[op], int(floating), hex(op))
                # One sqrt and one division per floating shape. Raw totals
                # already include one unit per executed instruction.
                extra = 2 * ((24 - 1) + (16 - 1)) if floating else 2 * (4 * (6 - 1) + 2 * (8 - 1))
                self.assertEqual(profile.totals(profile.whole_run(record))['op_weight'], extra)
                if integer or floating:
                    with self.assertRaisesRegex(ValueError, 'Unpriced SIMD'):
                        profile.instrument(binary, simd_model=None)
                else:
                    self.assertEqual(profile.instrument(binary, simd_model=None), profile.instrument(binary, simd_model=MODEL))
