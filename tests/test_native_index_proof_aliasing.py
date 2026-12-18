"""Native guard facts do not survive a write to the index.

The direct Wasm aliasing cases, plus native-only ones, built with the C
backend: every start agrees with the interpreter, traps included.
"""
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from crank_lang.frontend.frontend import Fault  # noqa: E402
from crank_lang.ir.ir import lower  # noqa: E402
from crank_lang.interpreter.runtime import Cell, Interpreter  # noqa: E402
import test_direct_wasm as scalar  # noqa: E402
from test_checked_mul64_differential import native_outcomes  # noqa: E402
from test_direct_index_proof_aliasing import (ARRAY_CASES, ARRAY_EXPORT, CASES, EXPORT,  # noqa: E402
                                              STARTS)

# Native also learns past an exit in the else branch, past a loop without
# break, across constant steps and through copies of the index.
NATIVE_CASES = {
    'else_exit_then_write': """
fn f(data: []u8, start: usize) -> u8 {
    mut i = start
    if i < data.len { i += 3 } else { return 0 }
    return data[i]
}
""",
    'step_past_slack': """
fn f(data: []u8, start: usize) -> u8 {
    mut i = start
    if i + 1 < data.len { i += 2  return data[i] }
    return 0
}
""",
    'step_down_then_up': """
fn f(data: []u8, start: usize) -> u8 {
    mut i = start
    if i < data.len and i > 0 { i -= 1  i += 1  return data[i] }
    return 0
}
""",
    'copy_then_lend': """
fn bump(pos: mut usize) { pos += 4 }
fn f(data: []u8, start: usize) -> u8 {
    mut i = start
    mut last: u8 = 0
    while i < data.len { let j = i  bump(mut i)  last = data[i] + data[j] }
    return last
}
""",
    'loop_exit_test_then_write': """
fn bump(pos: mut usize) -> bool { pos += 4  return false }
fn f(data: []u8, start: usize) -> u8 {
    mut i = start
    while i >= data.len or bump(mut i) { i -= 1 }
    return data[i]
}
""",
    'loop_exit_without_break': """
fn f(data: []u8, start: usize) -> u8 {
    mut i = start + 3
    while i >= data.len { i -= 2 }
    return data[i]
}
""",
    'checked_read_then_write': """
fn bump(pos: mut usize) { pos += 4 }
fn f(data: []u8, start: usize) -> u8 {
    mut i = start
    let first = data[i]
    bump(mut i)
    return first + data[i]
}
""",
}


@unittest.skipUnless(shutil.which('clang'), 'Clang is required')
class NativeIndexProofAliasingTests(unittest.TestCase):
    def test_slice_cases_match_the_interpreter(self):
        self.check({**CASES, **NATIVE_CASES}, EXPORT)

    def test_fixed_array_cases_match_the_interpreter(self):
        self.check(ARRAY_CASES, ARRAY_EXPORT)

    def check(self, cases_by_name, export):
        from crank_lang.backends.c.backend import build
        for name, source in cases_by_name.items():
            with self.subTest(case=name):
                checker = scalar.DirectWasmTests.checked(self, source + export)
                ir = lower(checker)
                fn = ir.functions[ir.exports['at']]
                vm, wanted = Interpreter(ir, limit=100000), []
                for start in STARTS:
                    try:
                        wanted.append({'value': str(vm.invoke(fn, {fn.attrs['params'][0].value: Cell(start)}))})
                    except Fault:
                        wanted.append({'trap': True})
                with tempfile.TemporaryDirectory() as temp:
                    build(checker, Path(temp), target='native', optimize=True, native_artifact='shared')
                    got = native_outcomes(Path(temp), [('at', (start,)) for start in STARTS], wanted)
                self.assertEqual(got, wanted)


if __name__ == '__main__':
    unittest.main()
