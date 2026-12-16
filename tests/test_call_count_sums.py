"""A recursive call count drops its overflow checks on every backend alike."""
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
from crank_lang.ir.call_count_sums import call_count_additions, wrap  # noqa: E402
from crank_lang.frontend.frontend import compile_source  # noqa: E402

SOURCE = """module tests.call_count_sums
import "core:io"
error Error { include io.Error }

fn count(depth: i32) -> i64 {
    if depth == 0 { return 1 }
    return 1 + count(depth - 1) + count(depth - 1)
}

fn unsigned(depth: i32) -> u64 {
    if depth == 0 { return 0 }
    return unsigned(depth - 1) + 1
}

fn zero(depth: i32) -> usize {
    if depth == 0 { return 1 }
    return 0 + zero(depth - 1) + 0
}

fn seeded(depth: i32, seed: i64) -> i64 {
    if depth == 0 { return seed }
    return 1 + seeded(depth - 1, seed)
}

fn weighted(depth: i32) -> i64 {
    if depth == 0 { return 1 }
    return 2 + weighted(depth - 1)
}

fn twice(depth: i32) -> i64 {
    if depth == 0 { return 0 }
    return 1 + twice(depth - 1) + 1
}

fn scaled(depth: i32) -> i64 {
    if depth == 0 { return 1 }
    return 1 + scaled(depth - 1) * 1
}

fn other(depth: i32) -> i64 {
    if depth == 0 { return 1 }
    return 1 + count(depth - 1)
}

fn narrow(depth: i32) -> i32 {
    if depth == 0 { return 1 }
    return 1 + narrow(depth - 1)
}

fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    with IO = stdio(host) {
        let input = try io.read_all(mut heap)
        print(count(10), unsigned(3), zero(3), weighted(3), twice(3), scaled(3), other(3), narrow(3))
        mut seed: i64 = 9223372036854775806
        if input.len > 0 { seed += 1 }
        print(seeded(1, seed))
    }
    return
}
"""
FIRST = b'2047 3 1 7 6 4 8 4\n'
QUALIFYING = {'count': 2, 'unsigned': 1, 'zero': 2}
WRAPPING = re.compile(r'= \(uni_(?:i64|u64|usize)\)\(\(uni_u64\)')
BACKENDS = ('interpreter', 'native', 'wasm', 'direct-wasm')
SHADOWED = """module tests.call_count_shadow
error Error { Failed }

fn count(depth: i32) -> i64 {
    if depth == 0 { return 1 }
    let count: i64 = 5
    return 1 + count(depth - 1)
}

fn main() -> Error!void {
    print(count(3))
    return
}
"""


def checked(source=SOURCE):
    _, _, checker, diagnostics = compile_source(source)
    return checker, diagnostics


class CallCountAnalysisTests(unittest.TestCase):
    def test_interpreter_and_typed_ir_select_the_same_functions(self):
        from crank_lang.ir.ir import lower
        from crank_lang.interpreter.runtime import Interpreter
        checker, diagnostics = checked()
        self.assertFalse(diagnostics)
        interpreter = Interpreter(checker)
        source = {name: len(interpreter.call_count_sums(fn)) for name, fn in checker.functions.items()}
        ir = lower(checker)
        typed = {name: len(call_count_additions(fn, ir.functions, ir.call_parts))
                 for name, fn in ir.functions.items()}
        expected = {name: QUALIFYING.get(name, 0) for name in typed}
        self.assertEqual(typed, expected)
        self.assertEqual({name: source[name] for name in typed}, expected)

    def test_a_self_call_is_the_resolved_callee_not_its_name(self):
        from crank_lang.ir.ir import lower
        checker, _ = checked()
        ir = lower(checker)
        fn = ir.functions['count']
        self.assertEqual(len(call_count_additions(fn, ir.functions, ir.call_parts)), 2)
        rebound = {**ir.functions, 'count': ir.functions['other']}
        self.assertFalse(call_count_additions(fn, rebound, ir.call_parts))
        self.assertFalse(call_count_additions(fn, {}, ir.call_parts))

    def test_a_local_cannot_shadow_the_counted_function(self):
        # Calls only ever resolve to module functions, and no local may reuse
        # one's name, so the callee of a counted call cannot be rebound.
        from crank_lang.ir.ir import lower
        from crank_lang.interpreter.runtime import Interpreter
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'shadow.crk')
            source.write_text(SHADOWED)
            check = subprocess.run([sys.executable, str(ROOT / 'crank'), 'check', str(source)],
                                   capture_output=True, text=True, timeout=60)
        self.assertNotEqual(check.returncode, 0)
        self.assertIn('E205', check.stdout + check.stderr)
        # Without the module loader the local is accepted, and the call still
        # resolves to the function: both analyses keep seeing the same callee.
        checker, diagnostics = checked(SHADOWED)
        self.assertFalse(diagnostics)
        self.assertEqual(len(Interpreter(checker).call_count_sums(checker.functions['count'])), 1)
        ir = lower(checker)
        self.assertEqual(len(call_count_additions(ir.functions['count'], ir.functions, ir.call_parts)), 1)

    def test_unchecked_addition_wraps(self):
        top = (1 << 63) - 1
        self.assertEqual(wrap(top + 1, 'i64'), -(1 << 63))
        self.assertEqual(wrap((1 << 64) - 1 + 1, 'u64'), 0)
        self.assertEqual(wrap(top + 1, 'usize'), 1 << 63)
        self.assertEqual(wrap(41 + 1, 'i64'), 42)


@unittest.skipUnless(shutil.which('clang') and shutil.which('node'), 'Clang and Node are required')
class CallCountBackendTests(unittest.TestCase):
    def test_every_backend_gives_the_same_results_and_faults(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'counts.crk')
            source.write_text(SOURCE)
            for data, fits in ((b'', True), (b'x', False)):
                for backend in BACKENDS:
                    with self.subTest(data=data, backend=backend):
                        run = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', str(source),
                                              '--backend', backend], input=data, capture_output=True, timeout=180)
                        self.assertEqual(run.returncode == 0, fits, run.stderr)
                        self.assertTrue(run.stdout.startswith(FIRST), run.stdout)
                        self.assertEqual(run.stdout[len(FIRST):].startswith(b'9223372036854775807\n'), fits)

    def test_native_and_clang_wasm_emit_only_the_counts_unchecked(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'counts.crk')
            source.write_text(SOURCE)
            for target in ('native', 'wasm'):
                with self.subTest(target=target):
                    out = Path(tmp, target)
                    extra = ['--native-artifact', 'exe'] if target == 'native' else []
                    subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(source), '--target', target,
                                    '--release', *extra, '-o', str(out)], check=True, capture_output=True, timeout=180)
                    emitted = (out / 'module.c').read_text()
                    self.assertEqual(len(WRAPPING.findall(emitted)), sum(QUALIFYING.values()))
                    self.assertGreaterEqual(emitted.count('= uni_checked_i64_add('), 7)
                    self.assertIn('= uni_checked_i32_add(', emitted)

    def test_direct_wasm_emits_the_counts_unchecked(self):
        from crank_lang.backends.direct_wasm.direct_wasm import build
        sizes = []
        with TemporaryDirectory() as tmp:
            for name, patch in (('ruled', None), ('checked', frozenset())):
                checker, _ = checked()
                out = Path(tmp, name)
                if patch is None: build(checker, out)
                else:
                    with mock.patch('crank_lang.backends.direct_wasm.direct_wasm.module_call_count_additions', return_value=patch):
                        build(checker, out)
                sizes.append((out / 'module.wasm').stat().st_size)
        self.assertLess(sizes[0], sizes[1])


if __name__ == '__main__':
    unittest.main()
