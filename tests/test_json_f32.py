"""Exact-decimal rounding across the JSON grammar and binary32 boundary."""
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

from tests.test_parse import BACKENDS, F32, midpoint_texts, nearest_bits


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/json-f32.crk'


class JsonF32Tests(unittest.TestCase):
    def test_exact_midpoints_and_neighbours(self):
        # Zero, the normal/subnormal transition, even and odd low bits near
        # one, and the threshold where rounding to nearest overflows.
        cases = []
        for bits in (0, 0x007fffff, 0x3f800000, 0x3f800001, 0x7f7fffff):
            for text in midpoint_texts(bits, F32):
                cases.extend((text, '-' + text))
        expected = [str(nearest_bits(text, F32, 'Error.JsonNumberOutOfRange')) for text in cases]
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                run = subprocess.run(
                    [sys.executable, ROOT / 'crank', 'run', '--backend', backend,
                     '--steps', '10000000', FIXTURE],
                    input='\n'.join(cases), text=True, capture_output=True,
                    cwd=ROOT, timeout=300)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout.splitlines(), expected)

    def test_freestanding_integer_reader_omits_float_tables(self):
        from crank_lang.interpreter.float_text import POW5_INVERSE
        marker = struct.pack('<Q', POW5_INVERSE[1] & ((1 << 64) - 1))
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'main.crk'
            for ty, fallback in (('i64', '0'), ('f32', '0.0')):
                with self.subTest(ty=ty):
                    source.write_text(
                        'import "core:json_number"\n'
                        f'export extern "C" fn json_read(data: []u8) -> {ty} {{\n'
                        f'    return json_number.read_{ty}(data) catch {fallback}\n'
                        '}\n')
                    output = Path(directory) / ty
                    run = subprocess.run(
                        [sys.executable, ROOT / 'crank', 'build', source, '--profile', 'freestanding',
                         '--target', 'wasm', '--wasm-backend', 'direct', '-o', output],
                        text=True, capture_output=True, cwd=ROOT, timeout=300)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    wasm = (output / 'module.wasm').read_bytes()
                    self.assertIn(b'json_read', wasm)
                    self.assertEqual(marker in wasm, ty == 'f32')
