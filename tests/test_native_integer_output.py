"""Check native decimal output across the complete signed and unsigned widths."""
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = '''import "base:mem"
import "core:io"

error Error { include mem.Error, include io.Error }

fn show() -> Error!void using IO {
    mut heap = system_allocator()
    let input = try io.read_all(mut heap)
    for i in 0..(input.len / 8) {
        let at = i * 8
        let signed = load_little_endian(input[0..input.len], i64, at)
        let unsigned = load_little_endian(input[0..input.len], u64, at)
        print(signed, unsigned)
    }
}

fn main(host: Host) -> Error!void {
    with IO = stdio(host) {
        try show()
    }
}
'''


@unittest.skipUnless(shutil.which('clang'), 'Clang needed for native output')
class NativeIntegerOutputTests(unittest.TestCase):
    def test_signed_and_unsigned_decimal_boundaries(self):
        modulus = 1 << 64
        values = {0, 1, (1 << 63) - 1, 1 << 63, modulus - 1}
        for exponent in range(1, 20):
            power = 10 ** exponent
            for nearby in (power - 1, power, power + 1):
                values.update((nearby, modulus - nearby))
        # Every pair appears both as a low group and between other digits.
        for pair in range(100):
            values.update((pair, 100 + pair, (100 + pair) * 100 + 7, modulus - 100 - pair))
        words = sorted(values)
        wire = b''.join(struct.pack('<Q', word) for word in words)
        signed_words = [word - modulus if word >= 1 << 63 else word for word in words]
        expected = ''.join(f'{signed} {unsigned}\n' for signed, unsigned in zip(signed_words, words)).encode('ascii')
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'print-integers.crk'
            source.write_text(PROGRAM, encoding='utf-8')
            for mode, options in (('debug', []), ('release', ['--release'])):
                with self.subTest(mode=mode):
                    output = Path(folder) / mode
                    built = subprocess.run([sys.executable, ROOT / 'crank', 'build', source, '-o', output,
                                            '--target', 'native', '--native-artifact', 'exe', *options],
                                           capture_output=True, timeout=120)
                    self.assertEqual(built.returncode, 0, built.stderr)
                    run = subprocess.run([output / host_target().program_name], input=wire, capture_output=True, timeout=10)
                    self.assertEqual((run.returncode, run.stderr), (0, b''))
                    self.assertEqual(run.stdout, expected)
                    if mode == "release" and sys.platform == "linux" and shutil.which("readelf"):
                        # Integer-only programs need no dynamic math dependency.
                        dynamic = subprocess.check_output(
                            ["readelf", "-d", output / "program"], text=True, timeout=10)
                        self.assertNotIn("[libm.so", dynamic)
