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
SUPPORTED = sys.platform in ('linux', 'darwin', 'win32')
POSIX_RUNTIME_TESTS = sys.platform in ('linux', 'darwin')


class FileReadDeadlineTests(unittest.TestCase):
    def build(self, source, output, *flags, target='native'):
        return subprocess.run([sys.executable, ROOT / 'crank', 'build', source, '--target', target,
                               '-o', output, *flags], cwd=output.parent, text=True, capture_output=True, timeout=120)

    @unittest.skipUnless(sys.platform == 'linux', 'native Linux token deadlines on pipe stdin')
    def test_stdin_token_wait_without_file_grants(self):
        import fcntl
        import select

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, out = root / 'main.crk', root / 'out'
            source.write_bytes(FIXTURE.with_name('stdin-token-deadline.crk').read_bytes())
            (root / 'crank.toml').write_text('[permissions]\nproject = ["input", "output", "clock", "threads"]\n')
            built = self.build(source, out, '--native-artifact', 'exe')
            self.assertEqual(built.returncode, 0, built.stderr)
            # Retain a duplicate solely to observe status flags on the same
            # open file description. The child remains the only reader.
            for blocking in (True, False):
                with self.subTest(blocking=blocking):
                    reader, writer = os.pipe()
                    with os.fdopen(reader, 'rb', buffering=0) as seen, os.fdopen(writer, 'wb', buffering=0) as send:
                        os.set_blocking(reader, blocking)
                        flags = fcntl.fcntl(reader, fcntl.F_GETFL)
                        with subprocess.Popen([out / 'program'], stdin=seen, stdout=subprocess.PIPE,
                                              stderr=subprocess.PIPE, cwd=root) as child:
                            try:
                                self.assertTrue(select.select([child.stderr], [], [], 10)[0], 'idle stdin never expired')
                                self.assertEqual(child.stderr.readline(), b'retry\n')
                                self.assertEqual(fcntl.fcntl(reader, fcntl.F_GETFL), flags)
                                send.write(b'x')
                                send.close()
                                output, errors = child.communicate(timeout=10)
                                self.assertEqual((child.returncode, output, errors), (0, b'expired 17\n1 120\n0 120\n', b''))
                                self.assertEqual(fcntl.fcntl(reader, fcntl.F_GETFL), flags)
                            finally:
                                if child.poll() is None: child.kill()

            # A closed writer can produce POLLHUP with or without POLLIN.
            # Queue the bytes before launching so this path is deterministic.
            for payload, expected in ((b'', b'0 17\n'), (b'xy', b'1 120\n')):
                with self.subTest(closed_writer=payload):
                    reader, writer = os.pipe()
                    with os.fdopen(reader, 'rb', buffering=0) as seen:
                        with os.fdopen(writer, 'wb', buffering=0) as send:
                            send.write(payload)
                        run = subprocess.run([out / 'program'], stdin=seen, capture_output=True, timeout=10)
                        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, expected, b''))
                        self.assertEqual(seen.read(), payload[1:])

            (root / 'data').write_bytes(b'xy')
            with (root / 'data').open('rb', buffering=0) as regular:
                run = subprocess.run([out / 'program'], stdin=regular, capture_output=True, timeout=10)
                self.assertEqual((run.returncode, run.stdout, run.stderr), (0, b'1 120\n', b''))
                self.assertEqual(regular.read(), b'y')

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

    @unittest.skipUnless(SUPPORTED, 'hosted Linux, macOS and Windows')
    def test_refuse_no_deadline_or_extra_work(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'main.crk'
            for text in [FIXTURE.read_text().replace('time.cancel_after(tasks, clock, span)', ''),
                         FIXTURE.read_text().replace('return try fs.read', 'print(1)\n    return try fs.read')]:
                source.write_text(text)
                run = self.build(source, source.parent / 'out', FLAG)
                self.assertIn(FLAG + ' requires a time.cancel_after scope', run.stderr)
                self.assertFalse((source.parent / 'out').exists())

    @unittest.skipUnless(POSIX_RUNTIME_TESTS, 'hosted Linux and macOS')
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
                        run = subprocess.run([out / 'program'], cwd=root, text=True, capture_output=True, timeout=60)
                        self.assertEqual(run.returncode, 0, run.stderr)
                        self.assertEqual(run.stdout, expired + ('Error.DeadlineExceeded\n65\n' if flags else '66\n'))
                    finally:
                        os.close(writer)

    @unittest.skipUnless(SUPPORTED, 'hosted Linux, macOS and Windows')
    def test_group_requires_explicit_options_and_permissions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, out = root / 'main.crk', root / 'out'
            original = FIXTURE.with_name('task-file-deadline-group.crk').read_text()
            flags = [FLAG, '--parallel-file-reads', '--threads', '2']
            for text, options, message in (
                    (original, [FLAG], FLAG + ' requires'),
                    (original, flags[:-1] + ['1'], '--parallel-file-reads requires'),
                    (original.replace('let second', 'print(1) let second'), flags, FLAG + ' with'),
                    (original.replace('task.Policy.join_all', 'task.Policy.fail_fast'), flags, FLAG + ' with')):
                source.write_text(text)
                run = self.build(source, out, *options)
                self.assertIn(message, run.stderr)
                self.assertFalse(out.exists())
            source.write_text(original)
            for denied in ('clock', 'threads', 'files', 'anywhere'):
                allowed = [x for x in ('clock', 'threads', 'files', 'anywhere', 'output') if x != denied]
                (root / 'crank.toml').write_text(f'[permissions]\nproject = {json.dumps(allowed)}\n')
                run = self.build(source, out, *flags)
                self.assertIn(f'error[E410]: project uses {denied}', run.stderr)
                self.assertFalse(out.exists())

    @unittest.skipUnless(POSIX_RUNTIME_TESTS, 'hosted Linux and macOS')
    def test_group_expiry_fallback_and_cursor_progress(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, out = root / 'main.crk', root / 'out'
            for name, data in [('left', b'ab'), ('middle', b'xy'), ('right', b'12')]:
                (root / name).write_bytes(data)
            original = FIXTURE.with_name('task-file-deadline-group.crk').read_text()
            pair = original.replace('let third = try spawn tasks, read(mut right, mut c)', '')
            frozen = pair.replace('time.monotonic(host), time.from_seconds(60)', 'time.test_clock(), time.from_nanos(1)')
            def check(text, expected, *extra, count=3, ordinary=False):
                source.write_text(text)
                built = self.build(source, out, FLAG, '--parallel-file-reads', '--threads', '2',
                                   '--native-artifact', 'exe', '--build-facts', *extra)
                self.assertEqual(built.returncode, 0, built.stderr)
                facts = json.loads((out / 'build.json').read_text())
                self.assertTrue(facts['file_read_deadlines'])
                self.assertTrue(facts['file_read_deadline_groups'])
                reads = facts['guarded_deadline_reads']
                expected_tasks = ['first', 'second', 'third'][:count]
                self.assertEqual([read['task'] for read in reads], expected_tasks)
                self.assertTrue(all(read['conditional']['deadline'] for read in reads))
                self.assertEqual('guarded_file_reads' in facts, ordinary)
                self.assertIn('-DUNI_THREADS=2', facts['compile'])
                run = subprocess.run([out / 'program'], cwd=root, text=True, capture_output=True, timeout=60)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout, expected)

            check(original, '97 120 49\n98 121 50\n')
            # Immediately reuse the same files in an ordinary guarded pair
            # and one deadline read. Neither inherits a completed group.
            mixed = original.replace("""    try fs.read(mut left, mut a)
    try fs.read(mut middle, mut b)
    try fs.read(mut right, mut c)""", """    try task_scope more = task.scope(task.parallel(host), task.Policy.join_all) {
        let x = try spawn more, fs.read(mut left, mut a)
        let y = try spawn more, fs.read(mut middle, mut b)
    }
    try task_scope last = task.scope(task.sequential(), task.Policy.join_all) {
        time.cancel_after(last, time.monotonic(host), time.from_seconds(60))
        let z = try spawn last, read(mut right, mut c)
    }""")
            check(mixed, '97 120 49\n98 121 50\n', ordinary=True)
            facts = json.loads((out / 'build.json').read_text())
            self.assertEqual(len(facts['guarded_file_reads']), 2)
            check(frozen, '97 120 0\n98 121 49\n', count=2)
            check(frozen.replace('from_nanos(1)', 'from_nanos(0)'), 'Error.DeadlineExceeded\n0 0 0\n97 120 49\n', count=2)
            # An empty FIFO rules out worker dispatch. The first wait uses up
            # the entire group's budget. A fresh budget would consume x or 1.
            (root / 'left').unlink()
            os.mkfifo(root / 'left')
            writer = os.open(root / 'left', os.O_RDWR | os.O_NONBLOCK)
            try:
                fifo = original.replace('time.from_seconds(60)', 'time.from_millis(100)')
                fifo = fifo.replace('    try fs.read(mut left, mut a)', '')
                check(fifo, 'Error.DeadlineExceeded\n0 0 0\n0 120 49\n', '--release', '--native-lto', 'none')
            finally:
                os.close(writer)

    @unittest.skipUnless(POSIX_RUNTIME_TESTS, 'hosted Linux and macOS')
    def test_positioned_deadline_fallback_uses_held_files_once(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            out = root / 'out'
            fixture = FIXTURE.with_name('task-file-deadline-at.crk')
            built = self.build(fixture, out, FLAG, '--parallel-file-reads', '--threads', '2',
                               '--release', '--native-lto', 'none')
            self.assertEqual(built.returncode, 0, built.stderr)
            def run(expected):
                result = subprocess.run([out / 'program'], cwd=root, text=True, capture_output=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected)

            (root / 'left').write_bytes(b'ab')
            (root / 'right').write_bytes(b'12')
            middle = root / 'middle'
            os.link(root / 'left', middle)
            # Duplicate file identity serializes all reads. Only the first
            # read advances its cursor, even when both names refer to one file.
            run('97 98 50\n98 97 49\n')
            middle.unlink()
            os.mkfifo(middle)
            writer = os.open(middle, os.O_RDWR | os.O_NONBLOCK)
            try:
                # A position is invalid for a FIFO. Its pending byte survives
                # until the ordinary read after the failed group's joins.
                os.write(writer, b'x')
                run('Error.ReadFailed\n97 0 50\n98 120 49\n')
            finally:
                os.close(writer)

    @unittest.skipUnless(POSIX_RUNTIME_TESTS, 'hosted Linux and macOS')
    def test_single_positioned_deadline_keeps_offset_and_cursor(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'held').write_bytes(b'ab')
            source, out = root / 'main.crk', root / 'out'
            original = (FIXTURE.read_text().replace('into: mut []u8) ->', 'into: mut []u8, pos: u64) ->')
                        .replace('fs.read(mut file, mut into)', 'fs.read_at(mut file, mut into, pos)')
                        .replace('tasks, read(mut file, mut into)', 'tasks, read(mut file, mut into, 1)')
                        .replace('task.parallel(host)', 'task.sequential()'))
            source.write_text(original.replace('mut into, 1)', 'mut into, 1 + 0)'))
            self.assertIn(FLAG + ' requires', self.build(source, out, FLAG).stderr)
            source.write_text(original.rstrip()[:-1] + '    try fs.read(mut file, mut a) print(a[0])\n}\n')
            built = self.build(source, out, FLAG)
            self.assertEqual(built.returncode, 0, built.stderr)
            result = subprocess.run([out / 'program'], cwd=root, text=True, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, 'Error.DeadlineExceeded\n33\n98\n98\n97\n')
