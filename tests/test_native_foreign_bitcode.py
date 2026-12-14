"""Pinned LLVM bitcode foreign inputs: admitted only under native LTO.

Bitcode is trusted input like a foreign object. The pin is the identity the
build's own Clang writes: producer, target triple and data layout.
"""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.backends.c.backend import build
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path
from crank_lang.backends.c import native_build

CLANG = shutil.which('clang')
TOOLS = all(shutil.which(tool) for tool in ('clang', 'ld.lld', 'llvm-bcanalyzer'))
SOURCE = ('extern "C" fn foreign_value(x:i32)->i32;\n'
          'fn main()->i32 {unsafe {return foreign_value(1)}}')
KERNEL = 'int foreign_value(int x) {return x+11;}\n'


@unittest.skipUnless(TOOLS, 'clang, ld.lld and llvm-bcanalyzer required')
class ForeignBitcodeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / 'out'
        path = self.root / 'main.crk'
        path.write_text(SOURCE)
        _, checker, diagnostics, _ = compile_path(path)
        self.assertEqual(diagnostics, [])
        self.ir = lower(checker)
        (self.root / 'kernel.c').write_text(KERNEL)

    def compile_c(self, name, *flags):
        output = self.root / name
        subprocess.run([CLANG, '-std=c11', '-O3', '-fPIC', *flags, '-c', self.root / 'kernel.c',
                        '-o', output], check=True, capture_output=True, timeout=30)
        return output

    def rejected(self, code, **options):
        with self.assertRaisesRegex(ValueError, code) as caught:
            build(self.ir, self.output, target='native', **options)
        self.assertFalse(self.output.exists())
        return str(caught.exception)

    def test_bitcode_links_under_thin_and_full_lto_and_is_recorded(self):
        for mode in ('thin', 'full'):
            with self.subTest(mode=mode):
                bitcode = self.compile_c(f'kernel-{mode}.bc', f'-flto={mode}')
                with patch('crank_lang.backends.c.compiler_process.run', wraps=subprocess.run) as spawned:
                    build(self.ir, self.output, target='native', native_artifact='exe', optimize=True,
                          native_lto=mode, foreign_bitcode=[bitcode])
                done = subprocess.run([self.output / 'program'], capture_output=True, timeout=10)
                self.assertEqual(done.returncode, 12)
                receipt = json.loads((self.output / 'module.native.json').read_text())
                self.assertEqual(receipt['foreign_objects'], [])
                self.assertEqual(receipt['native_lto'], mode)
                record, = receipt['foreign_bitcode']
                self.assertEqual(record['sha256'], native_build.digest_file(bitcode))
                self.assertEqual(record['resolved_path'], str(bitcode.resolve()))
                pin = receipt['bitcode_pin']
                self.assertTrue(pin['producer'].startswith('LLVM'))
                self.assertEqual({key: record[key] for key in pin}, pin)
                self.assertIn('version', json.dumps(receipt['tool']))
                link, = [call.args[0] for call in spawned.call_args_list
                         if any('foreign-objects' in str(arg) for arg in call.args[0])]
                staged, = [arg for arg in link if 'foreign-objects' in arg]
                self.assertTrue(staged.endswith(record['sha256'] + '.bc.o'), staged)

    def test_bitcode_without_lto_is_rejected_before_any_output(self):
        bitcode = self.compile_c('kernel.bc', '-flto=thin')
        self.rejected('E320', foreign_bitcode=[bitcode])

    def test_non_bitcode_content_and_wrong_suffix_are_rejected(self):
        elf = self.compile_c('elf.bc')
        self.rejected('E321', foreign_bitcode=[elf], native_lto='thin')
        bitcode = self.compile_c('kernel.o', '-flto=thin')
        self.rejected('E321', foreign_bitcode=[bitcode], native_lto='thin')
        truncated = self.root / 'short.bc'
        truncated.write_bytes(b'BC\xc0\xde')
        self.rejected('E321', foreign_bitcode=[truncated], native_lto='thin')

    def test_other_target_triple_is_rejected_before_link(self):
        try:
            foreign = self.compile_c('other.bc', '-flto=thin', '--target=wasm32-unknown-unknown')
        except subprocess.CalledProcessError:
            self.skipTest('this Clang has no second target')
        message = self.rejected('E322', foreign_bitcode=[foreign], native_lto='thin')
        self.assertIn('target triple', message)
        self.assertIn('wasm32', message)

    def test_other_clang_version_is_rejected_with_both_producers_named(self):
        bitcode = self.compile_c('kernel.bc', '-flto=thin')
        actual = native_build.bitcode_identity(bitcode)
        newer = {**actual, 'producer': 'LLVM99.0.0'}
        with patch('crank_lang.backends.c.native_build.compiler_bitcode_identity', return_value=newer):
            message = self.rejected('E322', foreign_bitcode=[bitcode], native_lto='thin')
        self.assertIn(actual['producer'], message)
        self.assertIn('LLVM99.0.0', message)
        self.assertIn('same Clang version', message)

    def test_object_only_receipt_has_no_bitcode_fields(self):
        obj = self.compile_c('kernel.o')
        build(self.ir, self.output, target='native', native_artifact='exe', foreign_objects=[obj])
        receipt = json.loads((self.output / 'module.native.json').read_text())
        self.assertFalse({'foreign_bitcode', 'bitcode_pin', 'native_lto'} & set(receipt))

    def test_cli_flag_requires_native_target(self):
        bitcode = self.compile_c('kernel.bc', '-flto=thin')
        done = subprocess.run([sys.executable, ROOT / 'crank', 'build', self.root / 'main.crk',
                               '--target', 'wasm', '--foreign-bitcode', bitcode, '-o', self.output],
                              capture_output=True, text=True, timeout=60)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('E320', done.stderr + done.stdout)


if __name__ == '__main__':
    unittest.main()
