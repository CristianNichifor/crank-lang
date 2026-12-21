"""Target-specific lowering and padding-insensitive element equality."""
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.c.backend import CBackend
from tools.checks.conformance import checked


FIXTURE = Path(__file__).parent / 'pass/native-byte-equality.crk'
SHORT_LENGTHS = Path(__file__).parent / 'pass/byte-slice-short-lengths.crk'
UNI = Path(__file__).parents[1] / 'crank'


class NativeByteEqualityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.emitter = CBackend(checked(FIXTURE))
        cls.source, _ = cls.emitter.generate()

    def function_body(self, source, name):
        symbol = self.emitter.function_symbols[name]
        # Generated private functions have a prototype followed by a definition.
        match = re.search(rf'^static (?:inline )?(?:__attribute__\(\(unused\)\) )?\w+ {symbol}\([^;\n]*\)\s*\{{(.*?)^\}}',
                          source, flags=re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(match, name)
        return match[1]

    def test_native_and_wasm_preprocessed_comparisons(self):
        for target in ('native', 'wasm32'):
            with self.subTest(target=target):
                args = ['clang', '-E', '-P', '-x', 'c']
                if target == 'wasm32':
                    args.extend(['--target=wasm32'])
                run = subprocess.run([*args, '-'], input=self.source, text=True,
                                     capture_output=True, check=True)
                byte_compare = self.function_body(run.stdout, 'same')
                # Both targets compare short byte slices as words; the wasm
                # runtime supplies memcmp for longer ones.
                self.assertIn('memcmp(', byte_compare)
                self.assertNotIn('for (', byte_compare)
                for name in ('float_same', 'record_same'):
                    body = self.function_body(run.stdout, name)
                    self.assertNotIn('memcmp(', body)
                    self.assertIn('for (', body)

    def test_differing_record_padding(self):
        fn = self.emitter.ir.functions['record_same']
        view = fn.attrs['params'][0].attrs['type']
        record, slice_type = self.emitter.ctype(view.elem), self.emitter.ctype(view)
        symbol = self.emitter.function_symbols['record_same']
        driver = f"""
#include <stddef.h>
int main(void) {{
    {record} a = {{.f_tag = 2, .f_value = 70000}}, b = a;
    _Static_assert(offsetof({record}, f_value) > 1, "fixture must have padding");
    ((unsigned char *)&a)[1] = 0x11;
    ((unsigned char *)&b)[1] = 0xee;
    {slice_type} left = {{&a, 1}}, right = {{&b, 1}};
    if (!{symbol}(left, right)) return 1;
    b.f_value++;
    return {symbol}(left, right) ? 2 : 0;
}}
"""
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder)
            path = dest / 'padding.c'
            path.write_text('#define main generated_main\n' + self.source + '\n#undef main\n' + driver)
            for opt in ('-O0', '-O2'):
                with self.subTest(opt=opt):
                    target = host_target()
                    exe = dest / target.program_name
                    subprocess.run(['clang', '-std=c11', opt, path, *target.link_options(),
                                    *target.math_library(), '-o', exe],
                                   capture_output=True, check=True)
                    subprocess.run([exe], capture_output=True, check=True)

    def test_short_lengths_match_byte_loop_on_every_backend(self):
        # Native compares up to 16 bytes as overlapping words; every length
        # pair from 0 to 24 must agree with a byte loop on all backends.
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                run = subprocess.run([sys.executable, UNI, 'test', '--backend', backend, SHORT_LENGTHS],
                                     capture_output=True, text=True)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertIn('PASS ', run.stdout)
                self.assertNotIn('FAIL', run.stdout)
