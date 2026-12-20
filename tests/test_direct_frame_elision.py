"""Frame elision: frameless functions never touch the shadow stack pointer."""
from pathlib import Path
import json
import tempfile
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.direct_wasm_memory import call_cycle_functions, without_frame
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar
from tools.profiling import wasm_instruction_profile as profile

SOURCE = """
pub error Error { Three = "three" }
type Row { value: u64, calls: u64 }
fn fold(digest: u64, value: u64) -> u64 { return (digest * 131 + value) % 2147483647 }
fn mix(digest: u64, byte: u8) -> u64 { return fold(digest, byte as u64) }
fn bucket_of(hash: u64, buckets: u64) -> u64 { return hash % buckets }
fn sum(bytes: []u8) -> u64 {
    mut total: u64 = 7
    for byte in bytes { total = mix(total, byte) }
    return total
}
fn at(bytes: []u8, index: usize) -> u8 { return bytes[index] }
fn pair(x: u8) -> [2]u8 { return [2]u8 {x, x + 1} }
fn bump(row: mut Row) -> u64 { row.calls += 1  return row.value }
fn checked(x: u64) -> Error!u64 { if x == 3 { fail Error.Three }  return x }
fn relay(x: u64) -> Error!u64 { return try checked(x) }
fn down(n: u64) -> u64 { if n == 0 { return 0 }  return down(n - 1) + 1 }
fn ping(n: u64) -> u64 { if n == 0 { return 0 }  return pong(n - 1) }
fn pong(n: u64) -> u64 { if n == 0 { return 1 }  return ping(n - 1) }
fn above(n: u64) -> u64 { return down(n) + 1 }
export extern "C" fn digest(x: u8) -> u64 {
    let data = pair(x)
    return bucket_of(sum(data), 1000003)
}
export extern "C" fn element(index: usize) -> u8 { return at(pair(40), index) }
export extern "C" fn zero_buckets(hash: u64) -> u64 { return bucket_of(hash, 0) }
export extern "C" fn overflow(x: u64) -> u64 { return fold(x, 1) }
export extern "C" fn effects(x: u64) -> u64 {
    mut row = Row {value: x, calls: 0}
    let total = fold(bump(mut row), bump(mut row)) + bump(mut row)
    assert_equal(row.calls, 3 as u64)
    return total
}
export extern "C" fn recovered(x: u64) -> u64 { return relay(x) catch 99 }
export extern "C" fn depth(n: u64) -> u64 { return above(n) }
export extern "C" fn parity(n: u64) -> u64 { return ping(n) }
"""
# bump writes through its caller's address and owns no storage of its own.
# pair builds its array literal straight into the caller's result slot.
# checked and relay return their error results by the internal convention
# (failed flag plus result globals), so neither needs a result slot.
FRAMELESS = {'fold', 'mix', 'bucket_of', 'sum', 'at', 'bump', 'checked', 'relay', 'zero_buckets',
             'overflow', 'pair'}
FRAMED = {'down', 'ping', 'pong', 'above', 'digest', 'element',
          'effects', 'recovered', 'depth', 'parity'}
MAX = (1 << 64) - 1


class FrameElisionTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked
    execute = scalar.DirectWasmTests.execute

    @classmethod
    def setUpClass(cls):
        cls.ir = lower(scalar.DirectWasmTests.checked(cls(), SOURCE))

    def stack_traffic(self, backend, binary):
        _, blocks, _ = profile.instrument(binary, backend.stack_global)
        names = {index: name for name, index in backend.functions.items()}
        traffic = dict.fromkeys(backend.functions, 0)
        for block in blocks:
            if block['function'] in names:
                traffic[names[block['function']]] += sum(
                    block['classes'][kind] for kind in ('frame_setup', 'sp_get', 'sp_set'))
        return traffic

    def test_only_slot_free_acyclic_functions_lose_their_frame(self):
        backend = DirectWasmBackend(self.ir, inline_calls=False)
        binary, _ = backend.generate()
        self.assertEqual(backend.frameless, FRAMELESS)
        self.assertEqual(set(backend.functions), FRAMELESS | FRAMED)
        traffic = self.stack_traffic(backend, binary)
        for name in sorted(backend.functions):
            with self.subTest(function=name):
                if name in FRAMELESS:
                    self.assertEqual(traffic[name], 0)
                else:
                    self.assertGreater(traffic[name], 0)
        baseline = DirectWasmBackend(self.ir, elide_frames=False)
        framed, _ = baseline.generate()
        self.assertEqual(baseline.frameless, set())
        self.assertTrue(all(self.stack_traffic(baseline, framed).values()))
        self.assertLess(len(binary), len(framed))

    def test_call_cycles_and_their_callers_keep_the_overflow_guard(self):
        cyclic = call_cycle_functions(self.ir)
        self.assertEqual(cyclic, {'down', 'ping', 'pong', 'above', 'depth', 'parity'})
        with self.assertRaisesRegex(ValueError, 'elide_frames must be a bool'):
            DirectWasmBackend(self.ir, elide_frames=1)

    def test_frame_is_kept_when_any_other_stack_pointer_use_remains(self):
        from crank_lang.backends.direct_wasm.wasm_binary import OP, const, global_get, global_set, local_get, local_set
        restore = local_get(3) + global_set(0)
        body = local_get(0) + restore + OP['return'] + const(1, 'i64') + restore
        self.assertEqual(without_frame(body, 3, 2, 0), local_get(0) + OP['return'] + const(1, 'i64'))
        for leftover in (local_get(3) + OP['drop'], local_get(2) + OP['drop'], global_get(0) + OP['drop'],
                         const(0, 'i32') + global_set(0), const(0, 'i32') + local_set(2), b'\xfd\x0c'):
            with self.subTest(leftover=leftover):
                self.assertIsNone(without_frame(body + leftover, 3, 2, 0))
        # Another global or local with the same encoding prefix is not a use.
        self.assertEqual(without_frame(local_get(4) + global_set(1), 3, 2, 0), local_get(4) + global_set(1))

    def test_interpreter_and_both_lowerings_agree(self):
        vectors = [('digest', [0]), ('digest', [7]), ('digest', [254]), ('digest', [255]),
                   ('element', [0]), ('element', [1]), ('element', [2]), ('element', [MAX]),
                   ('zero_buckets', [5]), ('overflow', [1]), ('overflow', [MAX]), ('overflow', [MAX // 131 + 1]),
                   ('effects', [0]), ('effects', [9]), ('effects', [MAX]),
                   ('recovered', [2]), ('recovered', [3]), ('depth', [0]), ('depth', [20]),
                   ('parity', [0]), ('parity', [7]), ('parity', [8]),
                   # A trap must leave the instance usable for the next call.
                   ('digest', [7]), ('effects', [9])]
        vm, cases, wanted = Interpreter(self.ir, limit=100000), [], []
        for name, args in vectors:
            fn = self.ir.functions[self.ir.exports[name]]
            try:
                value = vm.invoke(fn, {p.value: Cell(arg) for p, arg in zip(fn.attrs['params'], args, strict=True)})
                wanted.append({'value': str(value)})
            except Fault:
                wanted.append({'trap': True})
            cases.append((name, [str(arg) for arg in args]))
        self.assertIn({'trap': True}, wanted)
        for elide in (True, False):
            with self.subTest(elide_frames=elide), tempfile.TemporaryDirectory() as temp:
                binary, manifest = DirectWasmBackend(self.ir, elide_frames=elide).generate()
                (Path(temp) / 'module.wasm').write_bytes(binary)
                (Path(temp) / 'module.json').write_text(json.dumps(manifest))
                self.assertEqual(self.execute(Path(temp), cases), wanted)

    def test_only_ignored_bare_variants_lose_their_slot(self):
        ir = lower(self.checked("""
enum Choice { First, Last, Data(i32) }
enum Owned { Empty, Bytes(Buffer(u8)) }
fn discard(packet: Owned) -> i32 { return 9 }
export extern "C" fn owner() -> i32 { return discard(Owned.Empty) }
fn ignore(choice: Choice) -> i32 { return 7 }
fn inspect(choice: Choice, check: bool) -> i32 {
    if check {
        match choice {
            Choice.First { return 1 }
            Choice.Last { return 2 }
            Choice.Data(x) { return x }
        }
    }
    return 0
}
export extern "C" fn bare() -> i32 { return ignore(Choice.Last) }
export extern "C" fn observed() -> i32 { return inspect(Choice.Last, true) }
export extern "C" fn payload(x: i32) -> i32 { return ignore(Choice.Data(100 / x)) }
"""))
        for inline in (False, True):
            with self.subTest(inline=inline), tempfile.TemporaryDirectory() as temp:
                backend = DirectWasmBackend(ir, inline_calls=inline)
                binary, manifest = backend.generate()
                self.assertIn('bare', backend.frameless)
                self.assertNotIn('observed', backend.frameless)
                self.assertNotIn('payload', backend.frameless)
                self.assertNotIn('owner', backend.frameless)
                (Path(temp) / 'module.wasm').write_bytes(binary)
                (Path(temp) / 'module.json').write_text(json.dumps(manifest))
                cases = [('bare', []), ('observed', []), ('payload', ['0']), ('payload', ['1']), ('owner', [])]
                self.assertEqual(self.execute(Path(temp), cases),
                                 [{'value': '7'}, {'value': '2'}, {'trap': True}, {'value': '7'}, {'value': '9'}])

    def test_unbounded_recursion_still_traps_on_the_shadow_stack(self):
        with tempfile.TemporaryDirectory() as temp:
            binary, manifest = DirectWasmBackend(self.ir).generate()
            (Path(temp) / 'module.wasm').write_bytes(binary)
            (Path(temp) / 'module.json').write_text(json.dumps(manifest))
            # 3,000 frames of 16 bytes fit the 64 KiB stack; 5,000 do not.
            self.assertEqual(self.execute(Path(temp), [('depth', ['3000']), ('depth', ['5000']), ('depth', ['3'])]),
                             [{'value': '3001'}, {'trap': True}, {'value': '4'}])
            # The single-comparison guard traps at the same depth as the
            # two-step one: (65536 - 1024) / 16 frames less the callers' share.
            self.assertEqual(self.execute(Path(temp), [('depth', ['4029']), ('depth', ['4030'])]),
                             [{'value': '4030'}, {'trap': True}])


if __name__ == '__main__':
    unittest.main()
