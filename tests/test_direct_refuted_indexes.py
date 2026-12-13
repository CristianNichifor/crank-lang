"""A false `a or b` proves the index checks that its disjuncts always run."""
from pathlib import Path
import json
import tempfile
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar
from tools.profiling import wasm_instruction_profile as profile

SOURCE = """
fn tail(data: []u8, at: usize) -> i32 {
    mut i: usize = 0
    while i < data.len and data[i] != 200 { i += 1 }
    if at == data.len or data[at] == 2 or data[at] == 9 { return -1 }
    return data[at] as i32
}
fn bump(at: mut usize) -> bool { at += 1  return false }
fn stepped(data: []u8, start: usize) -> i32 {
    mut i: usize = 0
    while i < data.len and data[i] != 200 { i += 1 }
    mut at = start
    if data[at] == 7 or bump(mut at) or data[at] == 9 { return -1 }
    return data[at] as i32
}
fn guarded(data: []u8, at: usize) -> i32 {
    mut i: usize = 0
    while i < data.len and data[i] != 200 { i += 1 }
    if at > 5 and data[at] == 2 { return -1 }
    return data[at] as i32
}
export extern "C" fn tail_at(index: i32) -> i32 { let data = [4]u8 {1, 2, 3, 9}  return tail(data, index as usize) }
export extern "C" fn stepped_at(index: i32) -> i32 { let data = [4]u8 {1, 2, 3, 9}  return stepped(data, index as usize) }
export extern "C" fn guarded_at(index: i32) -> i32 { let data = [4]u8 {1, 2, 3, 9}  return guarded(data, index as usize) }
"""
I32 = (-(1 << 31), -1, 0, 1, 2, 3, 4, 5, 6, (1 << 31) - 2)


class RefutedIndexTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute

    @classmethod
    def setUpClass(cls):
        cls.ir = lower(scalar.DirectWasmTests.checked(cls(), SOURCE))

    def test_only_unproven_indexes_keep_a_guard(self):
        backend = DirectWasmBackend(self.ir, inline_calls=False)
        binary, _ = backend.generate()
        _, blocks, _ = profile.instrument(binary, backend.stack_global)
        # A write to the index between the reads, or a read that a false
        # condition may have skipped, keeps every check.
        expected = {'tail': 1, 'stepped': 3, 'guarded': 2}
        for name, count in expected.items():
            with self.subTest(function=name):
                guards = sum(block['classes']['trap_guard'] for block in blocks
                             if block['function'] == backend.functions[name])
                self.assertEqual(guards, count)

    def test_results_and_traps_match_the_interpreter(self):
        vectors = [(name, [index]) for name in ('tail_at', 'stepped_at', 'guarded_at') for index in I32]
        vm, cases, wanted = Interpreter(self.ir, limit=100000), [], []
        for name, args in vectors:
            fn = self.ir.functions[self.ir.exports[name]]
            try:
                value = vm.invoke(fn, {p.value: Cell(arg) for p, arg in zip(fn.attrs['params'], args, strict=True)})
                wanted.append({'value': str(value)})
            except Fault:
                wanted.append({'trap': True})
            cases.append((name, [str(arg) for arg in args]))
        self.assertGreater(sum('trap' in item for item in wanted), 9)
        self.assertGreater(sum('value' in item for item in wanted), 9)
        with tempfile.TemporaryDirectory() as temp:
            binary, manifest = DirectWasmBackend(self.ir).generate()
            (Path(temp) / 'module.wasm').write_bytes(binary)
            (Path(temp) / 'module.json').write_text(json.dumps(manifest))
            self.assertEqual(self.execute(Path(temp), cases), wanted)


if __name__ == '__main__':
    unittest.main()
