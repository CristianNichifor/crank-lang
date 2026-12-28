"""Word operations in core:bytes, including elimination of unused scans."""
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CRANK = [sys.executable, str(ROOT / 'crank.py')]
REPORT = ROOT / 'examples/cli/main.crk'


def expected(data):
    lines = data.count(b'\n') + (data != b'' and not data.endswith(b'\n'))
    digits = sum(48 <= byte <= 57 for byte in data)
    return f'bytes: {len(data)}\nlines: {lines}\ndigits: {digits}\nchecksum: {sum(data)}\n'


def inputs():
    """Both sides of the 32-byte switch and of the 1024-byte block, on random and saturating bytes."""
    source = random.Random(299)
    near = b'\n\x0b\x09/0:9\x8a\xb0\xb9\xff\x00'
    for size in (0, 1, 31, 32, 33, 39, 40, 1023, 1024, 1025, 1055, 1056, 2048, 5003):
        yield bytes(source.choices(near, k=size))
    yield bytes(range(256)) * 9
    for byte in (b'\n', b'9', b'\xff'):
        yield byte * 2055


class VisibleAsciiTests(unittest.TestCase):
    def test_unused_scan_keeps_emitted_c_and_direct_wasm_identical(self):
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        from crank_lang.frontend.modules import compile_path

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'

            def emit(source):
                path.write_text(source, encoding='utf-8')
                _, checker, diagnostics, _ = compile_path(path)
                self.assertEqual(diagnostics, [])
                return CBackend(checker).generate(), DirectWasmBackend(checker).generate()

            main = 'fn main() { print(1) }\n'
            extra = 'import "core:bytes"\n'
            self.assertEqual(emit(main), emit(extra + main))


class InspectTests(unittest.TestCase):
    def check(self, *options, command):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / 'out'
            built = subprocess.run([*CRANK, 'build', str(REPORT), *options, '--release', '-o', str(output)],
                                   cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            # Word lanes are ordinary integers: no engine needs SIMD128 for them.
            self.assertFalse((output / 'module.features.json').exists())
            for data in inputs():
                with self.subTest(length=len(data), start=data[:8]):
                    ran = subprocess.run(command(output), input=data, capture_output=True, timeout=60)
                    self.assertEqual((ran.returncode, ran.stderr), (0, b''))
                    self.assertEqual(ran.stdout.replace(b'\r\n', b'\n').decode(), expected(data))

    @unittest.skipUnless(shutil.which('clang'), 'requires Clang')
    def test_native(self):
        self.check('--target', 'native', command=lambda output: [str(next(output.glob('program*')))])

    @unittest.skipUnless(shutil.which('clang') and shutil.which('node'), 'requires Clang and Node')
    def test_clang_wasm(self):
        self.check('--target', 'wasm', command=self.node)

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_direct_wasm(self):
        self.check('--target', 'wasm', '--wasm-backend', 'direct', command=self.node)

    @staticmethod
    def node(output):
        return ['node', str(ROOT / 'runtime/js/wasm-call.mjs'), str(output)]


if __name__ == '__main__':
    unittest.main()
