"""Regression checks for the Node differential harness, without a C toolchain."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import build
from crank_lang.frontend.frontend import compile_source

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which('node')


@unittest.skipUnless(NODE, 'Node is not installed')
class WasmDifferentialTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def fixture(self, name, source):
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [], '\n'.join(d.message for d in diagnostics))
        directory = self.directory / name
        build(checker, directory)
        return directory

    def compare(self, reference, direct, stdin=''):
        return subprocess.run(
            [NODE, ROOT / 'runtime/js/wasm-differential.mjs', reference, direct],
            input=stdin, capture_output=True, text=True, timeout=10)

    def assert_mismatch(self, result):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('value: reference=', result.stderr)
        self.assertIn('direct=', result.stderr)
        self.assertEqual(result.stdout, '')

    def test_matched_noarg_returns(self):
        source = ('export extern "C" fn value() -> i32 { return 42 } '
                  'export extern "C" fn wide() -> u64 { return 18446744073709551615 } '
                  'export extern "C" fn empty() {}')
        reference = self.fixture('reference', source)
        direct = self.fixture('direct', source)
        result = self.compare(reference, direct)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['compared'], 3)

    def test_changed_return_is_rejected(self):
        reference = self.fixture('reference', 'export extern "C" fn value() -> i32 { return 42 }')
        direct = self.fixture('direct', 'export extern "C" fn value() -> i32 { return 43 }')
        self.assert_mismatch(self.compare(reference, direct))

    def test_input_consumption_is_observable_even_with_identical_output(self):
        reader = self.fixture('reader', 'import "core:io"\nexport extern "C" fn value(host: Host) { with IO = stdio(host) { '
                              'mut heap = system_allocator() let result = io.read_all(mut heap) } }')
        idle = self.fixture('idle', 'export extern "C" fn value() {}')
        result = self.compare(reader, idle, stdin='hello')
        self.assert_mismatch(result)
        self.assertIn('"consumed":5', result.stderr)

    def test_signed_zero_difference_is_rejected(self):
        for ty in ('f32', 'f64'):
            with self.subTest(type=ty):
                reference = self.fixture('reference', f'export extern "C" fn value() -> {ty} {{ return 0.0 }}')
                direct = self.fixture('direct', f'export extern "C" fn value() -> {ty} {{ return -0.0 }}')
                self.assert_mismatch(self.compare(reference, direct))

    def test_result_versus_trap_is_rejected(self):
        reference = self.fixture('reference', 'export extern "C" fn value() -> i32 { return 42 }')
        direct = self.fixture('direct', 'export extern "C" fn value() -> i32 { assert(false) return 42 }')
        for first, second in ((reference, direct), (direct, reference)):
            with self.subTest(reference=first.name):
                result = self.compare(first, second)
                self.assert_mismatch(result)
                self.assertIn('"trap":true', result.stderr)

    def test_malformed_module_is_rejected_before_execution(self):
        # Executing either valid fixture would hang. Both binaries must be
        # validated before the harness invokes any export.
        source = 'export extern "C" fn value() { while true {} }'
        for malformed in ('reference', 'direct'):
            with self.subTest(malformed=malformed):
                reference = self.fixture('reference', source)
                direct = self.fixture('direct', source)
                (self.directory / malformed / 'module.wasm').write_bytes(b'not a Wasm module')
                result = self.compare(reference, direct)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f'Invalid module: {self.directory / malformed}', result.stderr)
                self.assertEqual(result.stdout, '')

    def test_zero_entry_status_is_explicit(self):
        source = 'export extern "C" fn value(x: i32) -> i32 { return x }'
        reference = self.fixture('reference', source)
        direct = self.fixture('direct', source)
        result = self.compare(reference, direct)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout),
                         {'compared': 0, 'status': 'no-executable-entries'})


if __name__ == '__main__':
    unittest.main()
