"""A host JSON decoder must see the selected bytes as strings, including controls."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/json-string-containers.crk'


class JsonStringContainerTests(unittest.TestCase):
    def test_raw_utf8_spans(self):
        texts = ['', 'null', 'true', '1e300', '["x"]', '"key":2', '\\u0020',
                 'a\\b"c', 'é水🙂', '\u2028', ''.join(map(chr, range(32)))]
        pairs = [(a, b) for a in texts for b in texts]
        pairs.append(('\0' * 255, '\x1f' * 255))
        frames = bytearray()
        for key, value in pairs:
            a, b = key.encode(), value.encode()
            frames.extend((len(a), len(b)))
            frames.extend(a + b)
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                run = subprocess.run(
                    [sys.executable, ROOT / 'crank', 'run', '--backend', backend,
                     '--steps', '10000000', FIXTURE],
                    input=frames, capture_output=True, cwd=ROOT, timeout=300)
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                lines = run.stdout.split(b'\n')
                self.assertEqual(len(lines), 2 * len(pairs) + 1)
                for i, (key, value) in enumerate(pairs):
                    self.assertEqual(json.loads(lines[2 * i]), [key, value])
                    self.assertEqual(json.loads(lines[2 * i + 1]), {key: value})
