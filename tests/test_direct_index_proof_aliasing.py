"""Length-test proofs do not survive a write to the index.

Each case moves the index, or changes the view, between the test that proves
`i < s.len` and the index it would cover. Traps match the interpreter.
"""
from pathlib import Path
import json
import tempfile
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar

EXPORT = """
export extern "C" fn at(start: i32) -> i32 { let data = [6]u8 {1, 2, 3, 4, 5, 6}  return f(data, start as usize) as i32 }
"""
CASES = {
    'exit_test_then_write': """
fn bump(pos: mut usize) -> bool { pos += 4  return false }
fn f(data: []u8, start: usize) -> u8 {
    mut i = start
    mut last: u8 = 0
    while last < 200 {
        if i >= data.len or bump(mut i) { return last }
        last = data[i]
        i += 1
    }
    return last
}
""",
    'loop_test_then_write': """
fn bump(pos: mut usize) -> bool { pos += 4  return true }
fn f(data: []u8, start: usize) -> u8 {
    mut i = start
    mut last: u8 = 0
    while i < data.len and bump(mut i) { last = data[i] }
    return last
}
""",
    'chained_and_write': """
fn bump(pos: mut usize) -> bool { pos += 4  return true }
fn f(data: []u8, start: usize) -> u8 {
    mut i = start
    mut n: u8 = 0
    while n < 3 { if i < data.len and bump(mut i) and data[i] > 0 { return 9 }  n += 1 }
    return 0
}
""",
    'nested_and_write': """
fn bump(pos: mut usize) -> bool { pos += 4  return true }
fn f(data: []u8, start: usize) -> u8 {
    mut i = start
    mut n: u8 = 0
    while n < 3 { if i < data.len and (bump(mut i) and data[i] > 0) { return 9 }  n += 1 }
    return 0
}
""",
    'deferred_write_in_block': """
fn bump(pos: mut usize) { pos += 4 }
fn f(data: []u8, start: usize) -> u8 {
    mut i = start
    mut last: u8 = 0
    while i < data.len { if last < 100 { defer bump(mut i) }  last = data[i]  i += 1 }
    return last
}
""",
    'deferred_write_in_body': """
fn bump(pos: mut usize) { pos += 4 }
fn f(data: []u8, start: usize) -> u8 {
    mut i = start
    mut last: u8 = 0
    while i < data.len { defer bump(mut i)  last = data[i] }
    return last
}
""",
    'deferred_write_at_exit': """
fn bump(pos: mut usize) { pos += 4 }
fn g(data: []u8, i: mut usize) -> u8 {
    defer bump(mut i)
    if i >= data.len { return 0 }
    return data[i]
}
fn f(data: []u8, start: usize) -> u8 { mut i = start  let a = g(data, mut i)  return a + g(data, mut i) }
""",
    'write_before_index_in_statement': """
fn bump(pos: mut usize) -> u8 { pos += 4  return 1 }
fn f(data: []u8, start: usize) -> u8 {
    mut i = start
    mut last: u8 = 0
    while i < data.len { last = bump(mut i) + data[i] }
    return last
}
""",
    'shadowed_shorter_view': """
fn f(data: []u8, start: usize) -> u8 {
    mut i = start
    mut last: u8 = 0
    while i < data.len { let data = data[0..1]  last = data[i]  i += 1 }
    return last
}
""",
    'stale_remaining_alias': """
fn f(data: []u8, start: usize) -> u8 {
    mut i = start
    mut last: u8 = 0
    while last < 200 {
        if i >= data.len { return last }
        let r = data.len - i
        i += 2
        if r < 3 { return last }
        last = data[i + 2]
    }
    return last
}
""",
    'exit_body_breaks': """
fn f(data: []u8, start: usize) -> u8 {
    mut i = start
    mut last: u8 = 0
    while last < 100 { if i >= data.len { i += 1  break  return 0 }  last = data[i]  i += 1 }
    return data[i]
}
""",
}
# The first three were unsound: a later operand of the proving condition
# moved the index after the comparison.
TRAPPING = ('exit_test_then_write', 'loop_test_then_write', 'chained_and_write', 'nested_and_write',
            'deferred_write_in_block', 'write_before_index_in_statement', 'shadowed_shorter_view',
            'stale_remaining_alias', 'exit_body_breaks')
STARTS = range(9)
ARRAY_EXPORT = """
export extern "C" fn at(start: i32) -> i32 { let data = [6]u8 {1, 2, 3, 4, 5, 6}  return f(data, start as usize) as i32 }
"""
# The same writes against a literal bound that proves a fixed-array index.
ARRAY_CASES = {
    'array_exit_test_then_write': """
fn bump(pos: mut usize) -> bool { pos += 4  return false }
fn f(data: [6]u8, start: usize) -> u8 {
    mut i = start
    mut last: u8 = 0
    while last < 200 {
        if i >= 6 or bump(mut i) { return last }
        last = data[i]
        i += 1
    }
    return last
}
""",
    'array_loop_test_then_write': """
fn bump(pos: mut usize) -> bool { pos += 4  return true }
fn f(data: [6]u8, start: usize) -> u8 {
    mut i = start
    mut last: u8 = 0
    while i < 6 and bump(mut i) { last = data[i] }
    return last
}
""",
    'array_chained_and_write': """
fn bump(pos: mut usize) -> bool { pos += 4  return true }
fn f(data: [6]u8, start: usize) -> u8 {
    mut i = start
    mut n: u8 = 0
    while n < 3 { if i < 6 and bump(mut i) and data[i] > 0 { return 9 }  n += 1 }
    return 0
}
""",
}


class IndexProofAliasingTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute

    def test_traps_match_the_interpreter(self):
        self.check(CASES, EXPORT, TRAPPING)

    def test_fixed_array_traps_match_the_interpreter(self):
        self.check(ARRAY_CASES, ARRAY_EXPORT, tuple(ARRAY_CASES))

    def check(self, cases_by_name, export, trapping):
        for name, source in cases_by_name.items():
            ir = lower(scalar.DirectWasmTests.checked(self, source + export))
            fn = ir.functions[ir.exports['at']]
            vm, wanted = Interpreter(ir, limit=100000), []
            for start in STARTS:
                try:
                    wanted.append({'value': str(vm.invoke(fn, {fn.attrs['params'][0].value: Cell(start)}))})
                except Fault:
                    wanted.append({'trap': True})
            self.assertEqual(any('trap' in item for item in wanted), name in trapping, name)
            cases = [('at', [str(start)]) for start in STARTS]
            for inline in (True, False):
                with self.subTest(case=name, inline=inline), tempfile.TemporaryDirectory() as temp:
                    binary, manifest = DirectWasmBackend(ir, inline_calls=inline).generate()
                    (Path(temp) / 'module.wasm').write_bytes(binary)
                    (Path(temp) / 'module.json').write_text(json.dumps(manifest))
                    self.assertEqual(self.execute(Path(temp), cases), wanted)


if __name__ == '__main__':
    unittest.main()
