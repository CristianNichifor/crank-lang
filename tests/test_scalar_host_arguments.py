"""Typed adapters reject narrowing/wrapping before entering compiled code."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from native_exports import native_calls
from crank_lang.backends.c.backend import build, native_call
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.frontend import compile_source

ROOT = Path(__file__).resolve().parents[1]
TYPES = ('i32', 'u32', 'i64', 'u64', 'usize', 'u8', 'bool')


@unittest.skipUnless(shutil.which('clang') and shutil.which('node'), 'Clang/Node required')
class ScalarHostArguments(unittest.TestCase):
    def test_exact_boundaries_match_native_and_both_wasm_backends(self):
        source = '\n'.join(f'export extern "C" fn take_{t}(x:{t})->{t} {{return x}}' for t in TYPES)
        _, _, checker, errors = compile_source(source)
        self.assertEqual(errors, [])
        with tempfile.TemporaryDirectory() as tmp:
            native = Path(tmp)/'clang'
            direct = Path(tmp)/'direct'
            build(checker, native, target='both')
            build_direct(checker, direct)
            calls, expected = [], []
            for ty in TYPES:
                bits = 8 if ty in ('u8','bool') else 64 if ty in ('i64','u64','usize') else 32
                low = -(1 << (bits-1)) if ty.startswith('i') else 0
                high = 1 if ty == 'bool' else (1 << (bits-(ty.startswith('i'))))-1
                for value in (low, high):
                    with self.subTest(ty=ty, value=value):
                        calls.append(('take_'+ty, [str(value)]))
                        expected.append(value)
                        for directory in (native, direct):
                            result = subprocess.run(['node', ROOT/'runtime/js/wasm-call.mjs', directory,
                                                     'take_'+ty, str(value)], capture_output=True, text=True, timeout=15)
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertEqual(result.stdout.strip(), str(value))

            self.assertEqual(native_calls(native, calls), expected)

    def test_invalid_integer_adapters_reject_before_loading_module(self):
        # No binary is installed: argument errors must precede CDLL/instantiate.
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for ty, values in [('bool', ['-1','2','255']), ('u8',['-1','256']),
                              ('u32',['-1','4294967296']), ('i32',['-2147483649','2147483648']),
                              ('u64',['-1','18446744073709551616']),
                              ('i64',['-9223372036854775809','9223372036854775808']),
                              ('usize',['-1','18446744073709551616'])]:
                (directory/'module.json').write_text(json.dumps({'take':{'symbol':'take','params':[ty],'return':ty}}))
                for value in [*values, '1.5', '', '1_0', 'NaN']:
                    with self.subTest(ty=ty, value=value):
                        with self.assertRaises(ValueError): native_call(directory, 'take', [value])
                        result = subprocess.run(['node',ROOT/'runtime/js/wasm-call.mjs',directory,'take',value],
                                                capture_output=True,text=True,timeout=15)
                        self.assertNotEqual(result.returncode,0)
                        self.assertTrue('range' in result.stderr or 'decimal' in result.stderr,result.stderr)
                with self.assertRaises(ValueError): native_call(directory, 'take', [1.5])


if __name__ == '__main__':
    unittest.main()
