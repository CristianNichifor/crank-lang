"""A bounded loop's accumulator drops its overflow checks on every backend alike."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.c.native_build import host_target  # noqa: E402
from crank_lang.frontend.frontend import compile_source  # noqa: E402
from crank_lang.ir.loop_accumulators import bounded_accumulator_operations  # noqa: E402

SOURCE = """module tests.loop_accumulators
import "core:io"

error Error { include io.Error, TooLong = "too long" }

fn digit(byte: u8) -> bool { return byte >= 48 and byte <= 57 }

// The json shape: at most 18 steps of n * 10 + (0..9) from 0.
fn digits(data: []u8) -> Error!i64 {
    mut pos: usize = 0
    let negative = data.len > 0 and data[0] == 45
    if negative { pos += 1 }
    let start = pos
    mut n: i64 = 0
    if pos < data.len and data[pos] == 48 {
        pos += 1
    } else {
        while pos < data.len and digit(data[pos]) {
            if pos - start == 18 { fail Error.TooLong }
            n = n * 10 + ((data[pos] - 48) as i64)
            pos += 1
        }
    }
    if negative { n = -n }
    return n
}

// 19 steps reach 10^19 - 1, past i64: every check stays.
fn nineteen(data: []u8) -> Error!i64 {
    mut pos: usize = 0
    let start = pos
    mut n: i64 = 0
    while pos < data.len and digit(data[pos]) {
        if pos - start == 19 { fail Error.TooLong }
        n = n * 10 + ((data[pos] - 48) as i64)
        pos += 1
    }
    return n
}

// No predicate: a byte is 0..255, and 17 steps of n * 10 + 255 still fit.
fn bytes(data: []u8) -> i64 {
    mut count: usize = 0
    mut n: i64 = 0
    while count < data.len {
        if count >= 17 { break }
        n = n * 10 + (data[count] as i64)
        count += 1
    }
    return n
}

// A continue can skip the increment, so the step count is unbounded.
fn skipping(data: []u8) -> i64 {
    mut pos: usize = 0
    mut n: i64 = 0
    while pos < data.len and digit(data[pos]) {
        if pos == 18 { break }
        n = n * 10 + ((data[pos] - 48) as i64)
        pos += 1
        if n > 0 { continue }
    }
    return n
}

// A second write of the accumulator voids the proof.
fn rewritten(data: []u8) -> i64 {
    mut pos: usize = 0
    mut n: i64 = 0
    while pos < data.len and digit(data[pos]) {
        if pos == 18 { break }
        n = n * 10 + ((data[pos] - 48) as i64)
        pos += 1
        if n > 5 { n -= 1 }
    }
    return n
}

// An unknown entry value voids the proof.
fn seeded(data: []u8, seed: i64) -> i64 {
    mut pos: usize = 0
    mut n = seed
    while pos < data.len and digit(data[pos]) {
        if pos == 18 { break }
        n = n * 10 + ((data[pos] - 48) as i64)
        pos += 1
    }
    return n
}

fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    with IO = stdio(host) {
        let input = try io.read_all(mut heap)
        print(bytes(input), skipping(input), rewritten(input), seeded(input, 0))
        print(try nineteen(input))
        print(try digits(input))
    }
    return
}
"""
# digits: *, + and the u8 subtraction; bytes: * and +.
PROVEN = {'digits': 3, 'bytes': 2}
BACKENDS = ('interpreter', 'native', 'wasm', 'direct-wasm')
NINES = b'9' * 18
FIRST = b'633333333333333327 999999999999999999 888888888888888888 999999999999999999\n'
CHECKED_MUL = re.compile(r'= uni_checked_i64_mul\(')
# The group-by shape: one guard refuses a byte that is no digit and the eleventh digit.
GUARDED = """module tests.loop_accumulator_guards
fn value(data: []u8) -> u64 {
    mut pos: usize = 0
    mut digits: usize = 0
    mut n: u64 = 0
    while pos < data.len and data[pos] != 10 {
        if data[pos] < 48 or data[pos] > 57 or digits == 10 { return 0 }
        n = n * 10 + ((data[pos] - 48) as u64)
        digits += 1
        pos += 1
    }
    return n
}

fn main() {
    print(value([10]u8 { 52, 50, 57, 52, 57, 54, 55, 50, 57, 53 }), value([2]u8 { 49, 47 }), value([11]u8 { repeat 57 }))
}
"""
# A fresh byte on each iteration. Only the guard constrains its value.
BOUND_BYTE = GUARDED.replace('if data[pos] < 48 or data[pos] > 57',
                              'let byte = data[pos]\n        if byte < 48 or byte > 57')
BOUND_BYTE = BOUND_BYTE.replace('data[pos] - 48', 'byte - 48')
CHECKED_U64_MUL = re.compile(r'= uni_checked_u64_mul\(')


def lowered(source=SOURCE):
    from crank_lang.ir.ir import lower
    _, _, checker, diagnostics = compile_source(source)
    assert not diagnostics, diagnostics
    return lower(checker)


class LoopAccumulatorAnalysisTests(unittest.TestCase):
    def test_only_bounded_accumulators_are_proven(self):
        ir = lowered()
        found = {name: len(bounded_accumulator_operations(fn, ir.functions, ir.call_parts))
                 for name, fn in ir.functions.items()}
        self.assertEqual(found, {name: PROVEN.get(name, 0) for name in found})

    def test_a_guard_past_the_type_keeps_the_checks(self):
        # 18 steps of n * 10 + 9 end at 10^18 - 1; one more step leaves i64.
        ir = lowered(SOURCE.replace('== 18 { fail', '== 19 { fail'))
        self.assertFalse(bounded_accumulator_operations(ir.functions['digits'], ir.functions, ir.call_parts))

    def test_a_predicate_is_its_resolved_callee(self):
        ir = lowered()
        fn = ir.functions['digits']
        self.assertEqual(len(bounded_accumulator_operations(fn, ir.functions, ir.call_parts)), 3)
        # Without the predicate the digit is any u8: data[pos] - 48 may trap.
        self.assertFalse(bounded_accumulator_operations(fn, {}, ir.call_parts))

    def proven_in_guarded(self, old='', new=''):
        self.assertIn(old, GUARDED)
        ir = lowered(GUARDED.replace(old, new))
        return len(bounded_accumulator_operations(ir.functions['value'], ir.functions, ir.call_parts))

    def test_a_disjunct_of_the_guard_bounds_the_loop(self):
        # *, + and the u8 subtraction, which the two refused comparisons keep in 0..9.
        self.assertEqual(self.proven_in_guarded(), 3)

    def test_a_fresh_integer_binding_before_the_guard(self):
        def proven(source):
            ir = lowered(source)
            return len(bounded_accumulator_operations(ir.functions['value'], ir.functions, ir.call_parts))

        self.assertEqual(proven(BOUND_BYTE), 3)
        self.assertEqual(proven(BOUND_BYTE.replace('let byte', 'mut byte')), 0)
        self.assertEqual(proven(BOUND_BYTE.replace('byte < 48 or ', '')), 0)
        self.assertEqual(proven(BOUND_BYTE.replace('digits == 10', 'digits == 20')), 0)
        # Another expression in the initializer could reset the counter.
        reset = BOUND_BYTE.replace('fn value', 'fn reset(i: mut usize, b: u8) -> u8 { i = 0 return b }\nfn value')
        self.assertEqual(proven(reset.replace('let byte = data[pos]', 'let byte = reset(mut digits, data[pos])')), 0)

    def test_a_guard_without_the_counter_keeps_the_checks(self):
        self.assertEqual(self.proven_in_guarded(' or digits == 10', ''), 0)

    def test_a_guard_without_the_lower_bound_keeps_the_checks(self):
        # data[pos] - 48 may trap, so nothing of the update is selected.
        self.assertEqual(self.proven_in_guarded('data[pos] < 48 or ', ''), 0)

    def test_twenty_digits_leave_u64(self):
        self.assertEqual(self.proven_in_guarded('digits == 10', 'digits == 19'), 3)
        self.assertEqual(self.proven_in_guarded('digits == 10', 'digits == 20'), 0)

    def test_a_second_counter_write_keeps_the_checks(self):
        self.assertEqual(self.proven_in_guarded('        pos += 1\n', '        pos += 1\n        if n == 7 { digits = 0 }\n'), 0)

    def test_the_counter_base_must_copy_the_counter(self):
        ir = lowered(SOURCE.replace('    let start = pos\n    mut n: i64 = 0\n    if pos',
                                    '    let start = pos\n    pos += 1\n    mut n: i64 = 0\n    if pos'))
        self.assertFalse(bounded_accumulator_operations(ir.functions['digits'], ir.functions, ir.call_parts))


@unittest.skipUnless(shutil.which('clang') and shutil.which('node'), 'Clang and Node are required')
class LoopAccumulatorBackendTests(unittest.TestCase):
    def test_every_backend_gives_the_same_results_and_faults(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'accumulators.crk')
            source.write_text(SOURCE)
            cases = ((NINES, True, NINES + b'\n' + NINES + b'\n'), (b'-' + NINES, None, None),
                     (NINES + b'9', False, b''))
            for data, fits, tail in cases:
                outputs = set()
                for backend in BACKENDS:
                    with self.subTest(data=data, backend=backend):
                        run = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', str(source),
                                              '--backend', backend], input=data, capture_output=True, timeout=180)
                        lines = run.stdout.split(b'\n')
                        outputs.add((run.returncode == 0, b'\n'.join(lines[:3])))
                        if fits is not None:
                            self.assertEqual(run.returncode == 0, fits, run.stderr)
                            self.assertTrue(run.stdout.startswith(FIRST + tail), run.stdout)
                self.assertEqual(len(outputs), 1, outputs)

    def test_native_and_clang_wasm_emit_the_accumulators_unchecked(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'accumulators.crk')
            source.write_text(SOURCE)
            for target in ('native', 'wasm'):
                with self.subTest(target=target):
                    out = Path(tmp, target)
                    extra = ['--native-artifact', 'exe'] if target == 'native' else []
                    subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(source), '--target', target,
                                    '--release', *extra, '-o', str(out)], check=True, capture_output=True, timeout=180)
                    emitted = (out / 'module.c').read_text()
                    # nineteen, skipping, rewritten and seeded keep theirs.
                    self.assertEqual(len(CHECKED_MUL.findall(emitted)), 4)

    def test_bound_byte_preserves_the_index_check_on_all_backends(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'bound.crk')
            for index in ('pos', 'end'):
                text = BOUND_BYTE
                if index == 'end':
                    text = text.replace('mut pos:', 'let end = data.len\n    mut pos:')
                    text = text.replace('let byte = data[pos]', 'let byte = data[end]')
                ir = lowered(text)
                self.assertEqual(len(bounded_accumulator_operations(ir.functions['value'], ir.functions, ir.call_parts)), 3)
                source.write_text(text)
                for backend in BACKENDS:
                    with self.subTest(index=index, backend=backend):
                        run = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', str(source),
                                              '--backend', backend], capture_output=True, timeout=180)
                        if index == 'pos':
                            self.assertEqual((run.returncode, run.stdout), (0, b'4294967295 0 0\n'), run.stderr)
                        else:
                            self.assertNotEqual(run.returncode, 0)
                            self.assertIn(b'R004', run.stderr)

    def test_native_emits_the_guarded_digits_unchecked(self):
        with TemporaryDirectory() as tmp:
            for name, text, checked in (('bounded', GUARDED, 0), ('unbounded', GUARDED.replace(' or digits == 10', ''), 1)):
                with self.subTest(name=name):
                    source, out = Path(tmp, name + '.crk'), Path(tmp, name)
                    source.write_text(text.replace('loop_accumulator_guards', name))
                    subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(source), '--target', 'native',
                                    '--release', '--native-artifact', 'exe', '-o', str(out)],
                                   check=True, capture_output=True, timeout=180)
                    self.assertEqual(len(CHECKED_U64_MUL.findall((out / 'module.c').read_text())), checked)
                    run = subprocess.run([str(out / host_target().program_name)], capture_output=True, timeout=30)
                    reference = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', str(source)],
                                               capture_output=True, timeout=60)
                    self.assertEqual((run.returncode, run.stdout), (reference.returncode, reference.stdout), reference.stderr)
                    if name == 'bounded': self.assertEqual(run.stdout, b'4294967295 0 0\n')

    def test_direct_wasm_emits_the_accumulators_unchecked(self):
        from crank_lang.backends.direct_wasm.direct_wasm import build
        sizes = []
        with TemporaryDirectory() as tmp:
            for name, patch in (('proven', None), ('checked', frozenset())):
                _, _, checker, _ = compile_source(SOURCE)
                out = Path(tmp, name)
                if patch is None: build(checker, out)
                else:
                    with mock.patch('crank_lang.backends.direct_wasm.direct_wasm.module_bounded_accumulator_operations', return_value=patch):
                        build(checker, out)
                sizes.append((out / 'module.wasm').stat().st_size)
        self.assertLess(sizes[0], sizes[1])


if __name__ == '__main__':
    unittest.main()
