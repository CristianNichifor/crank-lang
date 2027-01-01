"""Hosted kernel writer locks across independent processes on local files."""
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/writer-lock-process.crk'
CRANK = [sys.executable, ROOT / 'crank']
TIMEOUT = 45


@unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'requires hosted POSIX directory locking')
class WriterLockProcessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.locks = self.root / 'database' / 'locks'
        self.locks.mkdir(parents=True)
        self.writer = self.locks / 'WRITER'
        self.marker = self.locks / 'CATALOG.LOCK'
        self.marker.write_bytes(b'legacy marker')

    def attempt(self, expected):
        result = subprocess.run(self.command, cwd=self.root, input=b'', capture_output=True, timeout=TIMEOUT)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, expected), result.stderr)
        self.assertFalse((self.root / 'database' / 'denied').exists())

    def status(self, process, expected):
        # The fixture writes one byte after each transition, then waits for
        # stdin. A timeout is a failure, never an indication of contention.
        ready, _, _ = select.select([process.stderr], [], [], TIMEOUT)
        self.assertTrue(ready, 'fixture did not report its lock state')
        self.assertEqual(process.stderr.read(1), expected)
        self.assertIsNone(process.poll())

    @contextmanager
    def holder(self):
        with subprocess.Popen(self.command, cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, bufsize=0) as process:
            try:
                self.status(process, b'H')
                yield process
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=TIMEOUT)

    def exercise(self):
        import fcntl

        with self.holder() as process:
            identity = self.writer.stat()
            self.attempt(b'Failure.LockBusy')
            self.assertIsNone(process.poll())
            process.kill()
            self.assertEqual(process.wait(timeout=TIMEOUT), -signal.SIGKILL)
        # No stale-owner check or filesystem repair between death and retry.
        self.attempt(b'ok')
        self.assertTrue(os.path.samestat(identity, self.writer.stat()))

        self.writer.write_bytes(b'preserve this file')
        for mode in (b'u', b'd'):
            with self.subTest(release=mode), self.holder() as process, self.writer.open('r+b') as probe:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                process.stdin.write(mode)
                self.status(process, b'R')
                # A separate open can lock again before the guest exits.
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertIsNone(process.poll())
                out, err = process.communicate(timeout=TIMEOUT)
                self.assertEqual((process.returncode, out.strip()), (0, b'ok'), err)
                self.assertTrue(os.path.samestat(identity, self.writer.stat()))
                self.assertEqual(self.writer.read_bytes(), b'preserve this file')
        self.assertEqual(self.marker.read_bytes(), b'legacy marker')

        # Probe both the final name and a directory component below the grant.
        outside = self.root / 'outside'
        outside.mkdir()
        target = outside / 'WRITER'
        self.writer.rename(target)
        self.writer.symlink_to(target)
        self.attempt(b'Failure.SymbolicLink')
        self.assertEqual(target.read_bytes(), b'preserve this file')
        target.unlink()
        self.locks.rename(self.root / 'original')
        self.locks.symlink_to(outside, target_is_directory=True)
        self.attempt(b'Failure.SymbolicLink')
        self.assertFalse(target.exists())

    def test_interpreter(self):
        self.command = [*CRANK, 'run', FIXTURE, '--backend', 'interpreter']
        self.exercise()

    @unittest.skipUnless(shutil.which('clang'), 'requires Clang')
    def test_native(self):
        # Launch the executable directly so SIGKILL targets the lock owner.
        output = self.root / 'build'
        built = subprocess.run([*CRANK, 'build', FIXTURE, '--target', 'native', '--native-artifact', 'exe',
                                '-o', output], cwd=ROOT, capture_output=True, timeout=180)
        self.assertEqual(built.returncode, 0, built.stderr)
        self.command = [output / 'program']
        self.exercise()
