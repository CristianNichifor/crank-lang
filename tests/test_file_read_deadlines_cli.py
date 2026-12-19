"""Public native deadline builds keep ordinary file and clock permissions."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/task-file-deadline.crk'
FLAG = '--file-read-deadlines'
SUPPORTED = sys.platform in ('linux', 'darwin')


class FileReadDeadlineTests(unittest.TestCase):
    def build(self, source, output, *flags, target='native'):
        return subprocess.run([sys.executable, ROOT / 'crank', 'build', source, '--target', target,
                               '-o', output, *flags], cwd=output.parent, text=True, capture_output=True, timeout=120)

    def test_refuse_unsupported_builds(self):
        cases = [('wasm', ()), ('both', ()), ('native', ('--emit', 'c')),
                 ('native', ('--profile', 'freestanding')), ('native', ('--memory-limit', '1MiB')),
                 ('native', ('--parallel-file-reads', '--threads', '2'))]
        if not SUPPORTED: cases.append(('native', ()))
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / 'out'
            for target, flags in cases:
                with self.subTest(target=target, flags=flags):
                    run = self.build(FIXTURE, output, FLAG, *flags, target=target)
                    self.assertNotEqual(run.returncode, 0)
                    self.assertIn(FLAG, run.stderr)
                    self.assertFalse(output.exists())

    def test_no_ambient_grants(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'main.crk'
            source.write_bytes(FIXTURE.read_bytes())
            grants = ['output', 'files', 'threads', 'clock', 'anywhere']
            for denied in grants[1:]:
                with self.subTest(denied=denied):
                    allowed = [x for x in grants if x != denied]
                    source.with_name('crank.toml').write_text(f'[permissions]\nproject = {json.dumps(allowed)}\n')
                    run = self.build(source, source.parent / 'out', FLAG)
                    self.assertIn(f'error[E410]: project uses {denied}', run.stderr)
                    self.assertFalse((source.parent / 'out').exists())

    @unittest.skipUnless(SUPPORTED, 'hosted Linux and macOS')
    def test_refuse_no_deadline_or_extra_work(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'main.crk'
            for text in [FIXTURE.read_text().replace('time.cancel_after(tasks, clock, span)', ''),
                         FIXTURE.read_text().replace('return try fs.read', 'print(1)\n    return try fs.read')]:
                source.write_text(text)
                run = self.build(source, source.parent / 'out', FLAG)
                self.assertIn(FLAG + ' requires a time.cancel_after scope', run.stderr)
                self.assertFalse((source.parent / 'out').exists())

    @unittest.skipUnless(SUPPORTED, 'hosted Linux and macOS')
    def test_live_fifo_deadline_and_build_isolation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, out, held = root / 'main.crk', root / 'out', root / 'held'
            os.mkfifo(held)
            expired = 'Error.DeadlineExceeded\n33\n65\n'
            for sequential, flags in [(False, [FLAG]), (True, [FLAG, '--release', '--native-lto', 'none']),
                                      (True, [])]:
                with self.subTest(flags=flags):
                    program = FIXTURE.read_text()
                    if sequential:
                        program = program.replace('task.parallel(host)', 'task.sequential()')
                        (root / 'crank.toml').write_text('[permissions]\nproject = ["output","files","clock","anywhere"]\n')
                    source.write_text(program)
                    built = self.build(source, out, '--native-artifact', 'exe', '--build-facts', *flags)
                    self.assertEqual(built.returncode, 0, built.stderr)
                    facts = json.loads((out / 'build.json').read_text())
                    self.assertEqual(facts.get('file_read_deadlines', False), bool(flags))
                    self.assertNotIn('guarded_file_reads', facts)
                    self.assertNotIn('-DUNI_THREADS=', ' '.join(facts['compile']))
                    generated = (out / 'module.c').read_text()
                    self.assertEqual('uni_task_file_deadline_enter(' in generated, bool(flags))
                    # The frozen clock consumes A. The monotonic scope waits
                    # for a second byte while the writer remains open.
                    writer = os.open(held, os.O_RDWR | os.O_NONBLOCK)
                    try:
                        os.write(writer, b'A' if flags else b'AB')
                        run = subprocess.run([out / 'program'], cwd=root, text=True, capture_output=True, timeout=5)
                        self.assertEqual(run.returncode, 0, run.stderr)
                        self.assertEqual(run.stdout, expired + ('Error.DeadlineExceeded\n65\n' if flags else '66\n'))
                    finally:
                        os.close(writer)
