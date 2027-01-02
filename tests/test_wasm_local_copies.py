"""Direct Wasm local copies keep their values at control and debug boundaries."""
from pathlib import Path
import subprocess
import tempfile
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import build
from crank_lang.backends.shared.wasm_binary import BLOCK_VOID, OP, const, local_get, local_set, local_tee, uleb
from crank_lang.backends.direct_wasm.wasm_code import remove_local_copies
from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Interpreter
import test_direct_wasm as scalar
from tools.checks.conformance import checked


class CopyInstructionsTests(unittest.TestCase):
    def test_set_and_tee_copies_forward_all_reads(self):
        original = local_get(0) + local_set(1) + local_get(1) + local_get(1) + OP['i32.add']
        expected = local_get(0) + local_get(0) + OP['i32.add']
        self.assertEqual(remove_local_copies(original), expected)
        original = local_get(0) + local_tee(1) + local_get(1) + OP['i32.add']
        self.assertEqual(remove_local_copies(original), expected)

    def test_unread_copy_removes_only_the_discarded_write(self):
        self.assertEqual(remove_local_copies(local_get(0) + local_set(1)), b'')
        self.assertEqual(remove_local_copies(local_get(0) + local_tee(1)), local_get(0))

    def test_decisions_wait_for_all_reads_of_repeated_destinations(self):
        first = local_get(0) + local_set(1)
        second = local_get(2) + local_set(1)
        read = local_get(1) + OP['drop']
        # The destination is dead throughout, read only after the second
        # assignment, read before both, or read after each.
        self.assertEqual(remove_local_copies(first + second), b'')
        self.assertEqual(remove_local_copies(first + second + read), first + local_get(2) + OP['drop'])
        self.assertEqual(remove_local_copies(read + first + second), read + first + second)
        self.assertEqual(remove_local_copies(first + read + second + read), first + read + second + read)

    def test_guard_does_not_change_fallthrough_or_consume_the_value(self):
        guard = OP['i32.eqz'] + OP['if'] + BLOCK_VOID + OP['unreachable'] + OP['end']
        original = local_get(0) + local_tee(1) + guard + local_get(1)
        self.assertEqual(remove_local_copies(original), local_get(0) + guard + local_get(0))

    def test_source_and_destination_overwrites(self):
        copy = local_get(0) + local_set(1)
        overwrite_source = const(4, 'i32') + local_set(0)
        overwrite_destination = const(3, 'i32') + local_set(1)
        for overwrite in (overwrite_source, overwrite_destination):
            original = copy + local_get(1) + overwrite + local_get(1) + OP['i32.add']
            with self.subTest(overwrite=overwrite):
                self.assertEqual(remove_local_copies(original), original)

    def test_one_copy_cannot_forward_another_across_a_write(self):
        first = local_get(0) + local_set(1)
        second = local_get(1) + local_set(2)
        overwrite = const(4, 'i32') + local_set(0)
        original = first + second + overwrite + local_get(2)
        self.assertEqual(remove_local_copies(original), first + overwrite + local_get(1))

    def test_copy_in_one_arm_cannot_reach_else_or_join(self):
        condition = local_get(0) + OP['if'] + BLOCK_VOID
        copy = local_get(0) + local_set(1)
        joined = condition + copy + OP['end'] + local_get(1)
        self.assertEqual(remove_local_copies(joined), joined)
        other_arm = condition + copy + OP['else'] + local_get(1) + OP['drop'] + OP['end']
        self.assertEqual(remove_local_copies(other_arm), other_arm)

    def test_loop_iteration_cannot_supply_a_copy_to_its_entry(self):
        original = (OP['loop'] + BLOCK_VOID + local_get(1) + OP['drop'] + local_get(0)
                    + local_set(1) + local_get(0) + OP['br_if'] + uleb(0) + OP['end'])
        self.assertEqual(remove_local_copies(original), original)


class LocalCopiesExecutionTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked
    generate = scalar.DirectWasmTests.generate
    execute = scalar.DirectWasmTests.execute
    direct = scalar.DirectWasmTests.direct
    differential = scalar.DirectWasmTests.differential

    def test_lending_a_scalar_does_not_change_its_copy(self):
        source = '''
fn increment(value: mut i32) { value += 1 }

export extern "C" fn snapshot(value: i32) -> i32 {
    mut current = value
    let snapshot = current
    increment(mut current)
    return 10 * snapshot + current
}
'''
        cases = [('snapshot', ['7']), ('snapshot', ['-7'])]
        self.assertEqual(self.differential(self.checked(source), cases), [{'value': '78'}, {'value': '-76'}])

    @unittest.skipUnless(scalar.NODE, 'Node is not installed')
    def test_debug_shadowed_locals_and_trap_site(self):
        source = '''export extern "C" fn shadow(value: i32) -> i32 {
    let saved = value
    if value > 0 {
        let saved = int.wrapping_add(value, 7)
        return int.wrapping_add(saved, saved)
    }
    return int.wrapping_add(saved, saved)
}

fn main() {
    let original = shadow(3)
    let copy = original
    print(copy / (original - original))
}
'''
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            path = directory / 'main.crk'
            path.write_text(source)
            program = checked(path)
            build(program, directory, trap_reports=True, line_table=True)
            plain = (directory / 'module.wasm').read_bytes()
            build(program, directory, trap_reports=True, line_table=True, dwarf=True)
            dwarf = (directory / 'module.wasm').read_bytes()
            self.assertTrue(dwarf.startswith(plain))
            self.assertGreaterEqual(dwarf.count(b'\x08saved\0'), 2)
            with self.assertRaises(Fault) as interpreted:
                Interpreter(program, lambda _: None).run()
            fault = interpreted.exception.diagnostic
            expected = f'{path}:{fault.token.line}:{fault.token.col}: error[{fault.code}]'
            result = subprocess.run([scalar.NODE, scalar.ROOT / 'runtime/js/wasm-call.mjs', directory, '__run'],
                                    capture_output=True, text=True, timeout=20)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(expected, result.stderr)
