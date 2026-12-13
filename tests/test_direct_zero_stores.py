"""Small error results are cleared with stores, leaving the bytes memory.fill would."""
from pathlib import Path
from unittest import mock
import json
import tempfile
import unittest

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar
from tools.profiling import wasm_instruction_profile as profile
from crank_lang.backends.direct_wasm.wasm_binary import OP, const, local_get, memory_op

SOURCE = """pub error Error { Three = "three", Nine = "nine" }

type Row { tag: u8, value: u64, small: u32 }
fn checked(x: u64) -> Error!u64 { if x == 3 { fail Error.Three }  return x }
fn relay(x: u64) -> Error!u64 { let value = try checked(x)  return value + 1 }
fn label(x: u64) -> str { if x == 0 { return "zero" }  return "other" }
fn row(x: u64) -> Error!Row { if x == 9 { fail Error.Nine }  return Row {tag: 7, value: x, small: 5} }
export extern "C" fn recovered(x: u64) -> u64 { return relay(x) catch 99 }
export extern "C" fn length(x: u64) -> usize { return label(x).len }
export extern "C" fn same(x: u64) -> bool { return label(x) == "zero" }
export extern "C" fn field(x: u64) -> u64 {
    let item = row(x) catch Row {tag: 1, value: 2, small: 3}
    return item.value + (item.small as u64) + (item.tag as u64)
}
"""
VECTORS = [('recovered', [0]), ('recovered', [3]), ('recovered', [(1 << 64) - 1]), ('length', [0]),
           ('length', [1]), ('same', [0]), ('same', [5]), ('field', [4]), ('field', [9])]


class ZeroStoreTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute

    @classmethod
    def setUpClass(cls):
        cls.ir = lower(scalar.DirectWasmTests.checked(cls(), SOURCE))

    def test_stores_cover_every_byte_once(self):
        zero = lambda valtype: const(0, valtype)
        self.assertEqual(memory.zero_stores(local_get(3), 15),
                         local_get(3) + zero('i64') + memory_op('i64.store', offset=0)
                         + local_get(3) + zero('i32') + memory_op('i32.store', offset=8)
                         + local_get(3) + zero('i32') + memory_op('i32.store16', offset=12)
                         + local_get(3) + zero('i32') + memory_op('i32.store8', offset=14))
        nested = memory.add_offset(memory.add_offset(local_get(2), 300), 24)
        self.assertEqual(memory.zero_stores(nested, 8),
                         local_get(2) + zero('i64') + memory_op('i64.store', offset=324))
        self.assertEqual(memory.zero_stores(local_get(0), 0), b'')
        self.assertEqual(len(memory.zero_stores(local_get(0), memory.INLINE_ZERO_BYTES)),
                         memory.INLINE_ZERO_BYTES // 8 * len(local_get(0) + zero('i64') + memory_op('i64.store')))

    def test_other_clears_keep_memory_fill(self):
        loaded = local_get(1) + memory_op('i32.load')
        for address, size in ((local_get(0), memory.INLINE_ZERO_BYTES + 1), (loaded, 8),
                              (local_get(0) + local_get(1) + OP['i32.add'], 8),
                              (local_get(0) + const(-8, 'i32') + OP['i32.add'], 8),
                              (local_get(0) + const(8, 'i32') + OP['i32.sub'], 8),
                              (const(64, 'i32'), 8), (b'', 8)):
            with self.subTest(address=address, size=size):
                self.assertIsNone(memory.zero_stores(address, size))

    def fills(self, backend, binary):
        _, blocks, _ = profile.instrument(binary, backend.stack_global)
        return sum(block['classes']['memory_fill'] for block in blocks)

    def test_stores_and_fill_agree_with_the_interpreter(self):
        vm, cases, wanted = Interpreter(self.ir, limit=100000), [], []
        for name, args in VECTORS:
            fn = self.ir.functions[self.ir.exports[name]]
            try:
                value = vm.invoke(fn, {p.value: Cell(arg) for p, arg in zip(fn.attrs['params'], args, strict=True)})
                wanted.append({'value': str(int(value))})
            except Fault:
                wanted.append({'trap': True})
            cases.append((name, [str(arg) for arg in args]))
        self.assertIn({'trap': True}, wanted)
        counts = {}
        for limit in (memory.INLINE_ZERO_BYTES, 0):
            with self.subTest(limit=limit), mock.patch.object(memory, 'INLINE_ZERO_BYTES', limit), \
                    tempfile.TemporaryDirectory() as temp:
                backend = DirectWasmBackend(self.ir)
                binary, manifest = backend.generate()
                counts[limit] = self.fills(backend, binary)
                (Path(temp) / 'module.wasm').write_bytes(binary)
                (Path(temp) / 'module.json').write_text(json.dumps(manifest))
                self.assertEqual(self.execute(Path(temp), cases), wanted)
        # String slots and the wider Row result keep their fill. checked and
        # relay return by the internal convention and clear no slot, and the
        # temporary recovered materializes for its catch is released without
        # a clear, so no small slot is left for stores to take over from fill.
        self.assertGreater(counts[memory.INLINE_ZERO_BYTES], 0)
        self.assertGreaterEqual(counts[0], counts[memory.INLINE_ZERO_BYTES])


if __name__ == '__main__':
    unittest.main()
