"""Target-specific lowering and padding-insensitive element equality."""
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from backend import CBackend
from conformance import checked


FIXTURE = Path(__file__).parent / 'pass/native-byte-equality.uni'


class NativeByteEqualityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.emitter = CBackend(checked(FIXTURE))
        cls.source, _ = cls.emitter.generate()

    def function_body(self, source, name):
        symbol = self.emitter.function_symbols[name]
        # Generated private functions have a prototype followed by a definition.
        match = re.search(rf'^static (?:inline )?\w+ {symbol}\([^;\n]*\)\s*\{{(.*?)^\}}',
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
                self.assertEqual('memcmp(' in byte_compare, target == 'native')
                self.assertEqual('for (' in byte_compare, target == 'wasm32')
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
                    exe = dest / 'padding'
                    subprocess.run(['clang', '-std=c11', opt, path, '-lm', '-o', exe],
                                   capture_output=True, check=True)
                    subprocess.run([exe], capture_output=True, check=True)
