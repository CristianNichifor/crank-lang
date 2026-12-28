"""Partial reads, competing failures and cancellation at a file-task join."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target


ROOT = Path(__file__).resolve().parents[1]
CRANK = [sys.executable, ROOT / 'crank']
FIXTURE = ROOT / 'tests/fixtures/task-file-partial-order.crk'


def expected(alias=False):
    # Both files are shorter than the three-byte header. 170 marks each
    # untouched byte. The last line of each case reads once from each cursor.
    right = '65 66 170' if alias else '67 170 170'
    both = f'65 66 170 {right}\n0 0 0\n'
    left_only = f'65 66 170 170 170 170\n0 1 {65 if alias else 67}\n'
    return ('left\n' + both + 'right\n' + both +
            'task cancelled\nleft\n' + left_only + 'task cancelled\n' + left_only).encode()


class PartialReadOrderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        (self.folder / 'left').write_bytes(b'AB')
        (self.folder / 'right').write_bytes(b'C')

    def check_run(self, command, *, alias=False):
        result = subprocess.run(command, cwd=self.folder, capture_output=True, timeout=90)
        self.assertEqual((result.returncode, result.stdout), (0, expected(alias)), result.stderr)

    def test_interpreter(self):
        self.check_run([*CRANK, 'run', '--backend', 'interpreter', FIXTURE])

    def test_compiled_backends(self):
        for backend in ('native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                self.check_run([*CRANK, 'run', '--backend', backend, FIXTURE])

    @unittest.skipUnless(sys.platform in ('linux', 'darwin', 'win32'), 'needs native thread support')
    def test_guarded_pairs_and_same_file_fallback(self):
        out = self.folder / 'out'
        subprocess.run([*CRANK, 'build', FIXTURE, '--target', 'native', '--threads', '2',
                        '--parallel-io', '--build-facts', '-o', out],
                       cwd=self.folder, check=True, timeout=120)
        facts = json.loads((out / 'build.json').read_text())
        self.assertCountEqual([(t['function'], t['task']) for t in facts['guarded_io']],
                              [(fn, task) for fn in ('implicit', 'reversed') for task in ('first', 'second')])
        command = [out / host_target().program_name]
        self.check_run(command)
        if sys.platform in ('linux', 'darwin'):
            right = self.folder / 'right'
            right.unlink()
            right.hardlink_to(self.folder / 'left')
            self.check_run(command, alias=True)
