"""Check the first-column CSV pipeline at stream, storage and output boundaries."""
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / 'applications/csv_counts/main.crk'
CRANK = [sys.executable, ROOT / 'crank']


class CsvCountsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        out = Path(folder.name) / 'app'
        subprocess.run([*CRANK, 'build', APP, '--target', 'native', '--native-artifact', 'exe',
                        '-o', out], check=True, capture_output=True, timeout=120)
        cls.program = out / host_target().program_name

    def test_examples(self):
        for data, expected in [(b'', b''), (b',\n\n,,', b',3\r\n'),
                               (APP.with_name('orders.csv').read_bytes(),
                                APP.with_name('expected.csv').read_text().replace('\n', '\r\n').encode())]:
            with self.subTest(data=data):
                proc = subprocess.run([self.program], input=data, capture_output=True, timeout=30)
                self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, expected, b''))

    def test_quote_pair_straddles_chunk_then_eof_in_first_field(self):
        # Four 255-byte rows and three bytes put the first quote of the pair at offset 1023.
        data = (b'z,' + b'x' * 252 + b'\n') * 4 + b'"ab""c",ok\r\n"line\nbreak",ok\n"ab""c"'
        expected = b'"ab""c",2\r\n"line\nbreak",1\r\nz,4\r\n'
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                proc = subprocess.run([*CRANK, 'run', '--backend', backend, APP], input=data,
                                      capture_output=True, timeout=120)
                self.assertEqual((proc.returncode, proc.stdout), (0, expected), proc.stderr)

    def test_bad_input_never_emits_a_partial_report(self):
        cases = [(b'ok,1\nbad,"foo', b'unterminated'),
                 (b'ok,' + b'x' * 257, b'CSV field'),
                 (b'\xff,1', b'UTF-8'),
                 (b''.join(b'%d\n' % i for i in range(1025)), b'1024 distinct keys')]
        for data, why in cases:
            with self.subTest(reason=why):
                proc = subprocess.run([self.program], input=data, capture_output=True, timeout=30)
                self.assertEqual((proc.returncode, proc.stdout), (1, b''))
                self.assertIn(why, proc.stderr)

    def test_full_table_accepts_duplicate_and_drains_through_a_pipe(self):
        keys = [b'%04d' % i + b'x' * 252 for i in range(1024)]
        expected = b''.join(k + (b',2\r\n' if k == keys[0] else b',1\r\n') for k in keys)
        with tempfile.TemporaryFile() as source:
            source.write(b'\n'.join([*reversed(keys), keys[0]]))
            source.seek(0)
            # Keep the Linux pipe smaller than the report and wait for output before draining.
            limits = {'pipesize': 4096} if sys.platform == 'linux' and sys.version_info >= (3, 10) else {}
            with subprocess.Popen([self.program], stdin=source, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, **limits) as proc:
                try:
                    if limits:
                        self.assertTrue(select.select([proc.stdout], [], [], 30)[0])
                        self.assertIsNone(proc.poll())
                    output, err = proc.communicate(timeout=30)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                self.assertEqual((proc.returncode, err), (0, b''))
                self.assertEqual(output, expected)
