"""Check the JSON grammar and rounding of generated finite float spellings."""
import json
from pathlib import Path
import random
import struct
import subprocess
import sys
import unittest

from tests.test_parse import BACKENDS, F32, F64, nearest_bits


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/json-write-float.crk'


class JsonWriteFloatTests(unittest.TestCase):
    def test_round_trip(self):
        rng = random.Random(249)
        pairs = [(0, 0), (1, 1), (0x80000000, 0x8000000000000000),
                 (0x007fffff, 0x000fffffffffffff), (0x00800000, 0x0010000000000000),
                 (0xff7fffff, 0xffefffffffffffff)]
        pairs.extend((rng.getrandbits(32), rng.getrandbits(64)) for _ in range(512))
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                cases = pairs[:32] if backend == 'interpreter' else pairs
                data = b''.join(struct.pack('<IQ', *pair) for pair in cases)
                run = subprocess.run(
                    [sys.executable, ROOT / 'crank', 'run', '--backend', backend,
                     '--steps', '10000000', FIXTURE],
                    input=data, capture_output=True, cwd=ROOT, timeout=300)
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                lines = run.stdout.decode('ascii').splitlines()
                self.assertEqual(len(lines), 2 * len(cases))
                for i, pair in enumerate(cases):
                    for j, (bits, form) in enumerate(zip(pair, (F32, F64))):
                        text = lines[2 * i + j]
                        if bits & form[2] == form[2]:
                            self.assertEqual(text, '')
                            continue
                        self.assertLessEqual(len(text), 24)
                        self.assertEqual(json.loads(text, parse_int=str, parse_float=str), text)
                        self.assertEqual(nearest_bits(text, form), bits, text)
