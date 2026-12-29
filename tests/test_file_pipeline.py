"""Scan files in bounded groups and compare pairs of files byte for byte."""
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from crank_lang.backends.c.native_build import host_target
from tests.test_file_pipeline_admission import check_build_facts


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / 'applications/file_pipeline/main.crk'
CRANK = [sys.executable, ROOT / 'crank']
BLOCK = 8192


def reference(data):
    words = data.split()
    longest = max(map(len, words), default=0)
    lines = data.count(b'\n')
    return f'bytes {len(data)} lines {lines} words {len(words)} longest {longest}\n'.encode()


def comparison(left, right):
    if left == right:
        return 0, b'equal\n'
    offset = next((i for i, (a, b) in enumerate(zip(left, right)) if a != b), min(len(left), len(right)))
    return 1, f'different {offset}\n'.encode()


def compare_probe(folder):
    """Fragment the inputs differently and trace cleanup even before the first read."""
    source = folder / 'compare_io.c'
    source.write_text(r"""#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

// In the sequential timed command only, each delivered byte costs one
// millisecond. A reset budget on each block or fragment changes the result.
static long delivered;

int clock_gettime(clockid_t id, struct timespec *out) {
    if (id == CLOCK_MONOTONIC && getenv("PIPELINE_BYTE_CLOCK")) {
        *out = (struct timespec){10 + delivered / 1000, (delivered % 1000) * 1000000};
        return 0;
    }
    int (*real_now)(clockid_t, struct timespec *) = dlsym(RTLD_NEXT, "clock_gettime");
    return real_now(id, out);
}

static int matches(int fd, const char *path) {
    struct stat file, expected;
    return path && *path && fd > STDERR_FILENO && !fstat(fd, &file) && !stat(path, &expected) &&
           file.st_dev == expected.st_dev && file.st_ino == expected.st_ino;
}

ssize_t read(int fd, void *data, size_t size) {
    ssize_t (*real_read)(int, void *, size_t) = dlsym(RTLD_NEXT, "read");
    // Let one fragment through in the second block before failing.
    if (matches(fd, getenv("FAIL_READ")) && lseek(fd, 0, SEEK_CUR) > 8192) {
        errno = EIO;
        return -1;
    }
    if (matches(fd, "left") && size > 257) size = 257;
    if (matches(fd, "right") && size > 509) size = 509;
    // In the timed comparison, split each 257-byte left fragment again.
    if (getenv("PIPELINE_BYTE_CLOCK") && matches(fd, "right") && size > 127) size = 127;
    ssize_t n = real_read(fd, data, size);
    if (n > 0 && getenv("PIPELINE_BYTE_CLOCK") && (matches(fd, "left") || matches(fd, "right"))) {
        delivered += n;
    }
    return n;
}

static int pipeline_input(int fd) { return matches(fd, "left") || matches(fd, "right"); }
#include "pipeline-clock-read.h"

int close(int fd) {
    int (*real_close)(int) = dlsym(RTLD_NEXT, "close");
    int left = matches(fd, "left"), right = matches(fd, "right");
    int fail = matches(fd, getenv("FAIL_CLOSE"));
    const char *fault = getenv("FAIL_READ");
    if ((left || right) && fault && *fault && !getenv("PIPELINE_BYTE_CLOCK")) {
        // A failed fill keeps its partial cursor. Its join_all sibling
        // finishes the whole second block even when the left join fails.
        off_t expected = matches(fd, fault) ? 8192 + (left ? 257 : 509) : 16384;
        if (lseek(fd, 0, SEEK_CUR) != expected) write(STDERR_FILENO, "wrong cursor\n", 13);
    }
    if ((left || right) && getenv("PIPELINE_BYTE_CLOCK")) {
        long expected = atol(getenv(left ? "LEFT_CURSOR" : "RIGHT_CURSOR"));
        if (lseek(fd, 0, SEEK_CUR) != expected) write(STDERR_FILENO, "wrong cursor\n", 13);
    }
    int status = real_close(fd);
    if (left) write(STDERR_FILENO, "closed left\n", 12);
    if (right) write(STDERR_FILENO, "closed right\n", 13);
    if (fail) { errno = EIO; return -1; }
    return status;
}
""")
    library = folder / 'compare_io.so'
    subprocess.run(['clang', '-shared', '-fPIC', '-I', ROOT / 'tests/support', source, '-o', library, '-ldl'],
                   check=True, capture_output=True, timeout=30)
    return library


class FilePipelineTests(unittest.TestCase):
    def test_timed_comparison_on_each_backend(self):
        app = APP.with_name('timed_compare.crk')
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work).resolve()
            left, right = folder / 'left file', folder / 'right file'
            left.write_bytes(b'\xff\x00z')
            for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                for millis, data, code, output in (
                        (0, b'x', 2, b''),
                        (60000, b'\xff\x00z', 0, b'equal\n'),
                        (60000, b'\xff\x00', 1, b'different 2\n'),
                        (60000, b'\xff\x00zextra', 1, b'different 3\n'),
                        (60000, b'\xffX', 1, b'different 1\n')):
                    with self.subTest(backend=backend, millis=millis, data=data):
                        right.write_bytes(data)
                        run = subprocess.run([*CRANK, 'run', '--backend', backend, app, '--',
                                              str(millis), left, right], capture_output=True, timeout=120)
                        self.assertEqual((run.returncode, run.stdout), (code, output), run.stderr)
                        if code == 2:
                            self.assertIn(b'deadline exceeded, verified bytes 0', run.stderr)

    @unittest.skipUnless(sys.platform == 'linux' and shutil.which('clang'), 'requires clang and LD_PRELOAD')
    def test_single_budget_across_blocks_and_short_reads(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work).resolve()
            out = folder / 'timed'
            subprocess.run([*CRANK, 'build', APP.with_name('timed_compare.crk'), '--target', 'native',
                            '--native-artifact', 'exe', '-o', out], check=True, capture_output=True, timeout=120)
            program = out / host_target().program_name
            # Keep the writer open and idle, first with no data, then
            # after a short read. Both would block forever without a live
            # deadline. Reuse this native build and check the regular path below.
            fifo = folder / 'pipe'
            os.mkfifo(fifo)
            peer = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
            try:
                (folder / 'plain').write_bytes(b'x')
                for first, second, prefix in [('pipe', 'plain', b''), ('plain', 'pipe', b'x')]:
                    with self.subTest(first=first):
                        if prefix:
                            self.assertEqual(os.write(peer, prefix), len(prefix))
                        run = subprocess.run([program, '250', first, second], cwd=folder,
                                             capture_output=True, timeout=10)
                        self.assertEqual((run.returncode, run.stdout, run.stderr),
                                         (2, b'', b'deadline exceeded, verified bytes 0\n'))
                        with self.assertRaises(BlockingIOError):
                            os.read(peer, 1)
                # A short left fragment can also be decisive. Keep its
                # writer open after a mismatch or a longer left prefix.
                for right_data, sent, offset in ((b'xyz', b'x!', 1), (b'x', b'xy', 1), (b'', b'x', 0)):
                    with self.subTest(right=right_data, sent=sent):
                        (folder / 'plain').write_bytes(right_data)
                        self.assertEqual(os.write(peer, sent), len(sent))
                        run = subprocess.run([program, '2000', 'pipe', 'plain'], cwd=folder,
                                             capture_output=True, timeout=10)
                        self.assertEqual((run.returncode, run.stdout, run.stderr),
                                         (1, f'different {offset}\n'.encode(), b''))
                        with self.assertRaises(BlockingIOError):
                            os.read(peer, 1)
                # A decisive fragment must not wait for EOF. The next
                # byte after a longer right prefix stays in the pipe.
                for left_data, sent, offset, unread in (
                        (b'xyz', b'x!', 1, b''),
                        (b'x', b'xyz', 1, b'z'),
                        (b'', b'yz', 0, b'z'),
                        (b'x' * BLOCK, b'x!', 1, b'')):
                    with self.subTest(length=len(left_data), sent=sent):
                        (folder / 'plain').write_bytes(left_data)
                        self.assertEqual(os.write(peer, sent), len(sent))
                        run = subprocess.run([program, '2000', 'plain', 'pipe'], cwd=folder,
                                             capture_output=True, timeout=10)
                        self.assertEqual((run.returncode, run.stdout, run.stderr),
                                         (1, f'different {offset}\n'.encode(), b''))
                        if unread:
                            self.assertEqual(os.read(peer, 8), unread)
                        with self.assertRaises(BlockingIOError):
                            os.read(peer, 1)
            finally:
                os.close(peer)
            probe = compare_probe(folder)
            data = bytes(range(256)) * 70
            for name in ('left', 'right'):
                (folder / name).write_bytes(data)
            expired = b'deadline exceeded, verified bytes 8192'
            # Expire in the left fill, in the right fill, and after the
            # final fragment but before the comparison. A close fault
            # must never hide an earlier deadline or read failure.
            for millis, left, right, fault, close, diagnostic in (
                    (0, 0, 0, '', '', b'deadline exceeded, verified bytes 0'),
                    (16385, 8192 + 257, 8192, '', '', expired),
                    (16384 + 258, 8192 + 257, 8192 + 127, '', 'left', expired),
                    (32768, 16384, 16384, '', '', expired),
                    (60000, 8192 + 257, 8192 + 127, 'right', 'right', b'input read failed'),
                    (60000, 8192 + 257, 8192 + 257, 'left', 'right', b'input read failed'),
                    (60000, len(data), len(data), '', 'right', b'file close failed'),
                    (60000, len(data), len(data), '', '', None)):
                for fallback in (False, True):
                    with self.subTest(fallback=fallback, millis=millis, fault=fault, close=close):
                        env = {**os.environ, 'LD_PRELOAD': str(probe), 'PIPELINE_BYTE_CLOCK': '1',
                               'LEFT_CURSOR': str(left), 'RIGHT_CURSOR': str(right),
                               'FAIL_READ': fault, 'FAIL_CLOSE': close}
                        if fallback:
                            env['PIPELINE_NO_NOWAIT'] = '1'
                        else:
                            env.pop('PIPELINE_NO_NOWAIT', None)
                        run = subprocess.run([program, str(millis), 'left', 'right'], cwd=folder, env=env,
                                             capture_output=True, timeout=30)
                        expected = (2, b'') if diagnostic else (0, b'equal\n')
                        self.assertEqual((run.returncode, run.stdout), expected, run.stderr)
                        self.assertEqual(run.stderr.splitlines(), [b'closed left', b'closed right'] +
                                         ([diagnostic] if diagnostic else []))
            # Match one block, one left fragment and one right fragment,
            # then differ within the next right read.
            offset = BLOCK + 257 + 127 + 5
            (folder / 'right').write_bytes(data[:offset] + b'!' + data[offset + 1:])
            env = {**os.environ, 'LD_PRELOAD': str(probe), 'PIPELINE_BYTE_CLOCK': '1',
                   'LEFT_CURSOR': str(BLOCK + 2 * 257), 'RIGHT_CURSOR': str(BLOCK + 257 + 2 * 127)}
            run = subprocess.run([program, '60000', 'left', 'right'], cwd=folder, env=env,
                                 capture_output=True, timeout=30)
            self.assertEqual((run.returncode, run.stdout, run.stderr),
                             (1, f'different {offset}\n'.encode(), b'closed left\nclosed right\n'))
            for args in ([], ['1'], ['1', 'left'], ['0', 'left', 'right', 'extra'], ['1', '', 'right'],
                         ['-1', 'left', 'right'], ['4294967296', 'left', 'right'], ['bad', 'left', 'right']):
                run = subprocess.run([program, *args], cwd=folder, capture_output=True, timeout=30)
                self.assertEqual((run.returncode, run.stdout, run.stderr),
                                 (2, b'', b'usage: timed_compare MILLISECONDS LEFT RIGHT\n'), args)

    def test_scans_run_beside_one_another(self):
        report = json.loads(subprocess.check_output([*CRANK, 'effects', APP], timeout=60))
        expected = [(function, task, 'pool', [peer for peer in group if peer != task])
                    for function, group in [('pair', 'ab'), ('trio', 'abc'), ('quartet', 'abcd')] for task in group]
        scans = [t for t in report['tasks'] if t['function'] in ('pair', 'trio', 'quartet')]
        self.assertEqual([(t['function'], t['task'], t['runs'], t['beside']) for t in scans], expected)

    def test_named_file_on_each_backend(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'data file'
            for mode, data in (
                ([], b'\x00\xff \r\n' + b'a' * BLOCK + b'\tlast'),
                (['--wide'], b'\x00\xff \r\n' + b'a' * (2 * BLOCK) + b'\tlast'),
            ):
                path.write_bytes(data)
                for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                    with self.subTest(backend=backend, mode=mode):
                        budget = ['--steps', '1000000'] if backend == 'interpreter' else []
                        result = subprocess.run([*CRANK, 'run', '--backend', backend, *budget, APP, '--', *mode, path],
                                                capture_output=True, timeout=120)
                        self.assertEqual((result.returncode, result.stdout), (0, reference(data)), result.stderr)

    def test_threaded_and_sequential_native_agree_on_boundaries_and_errors(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'input'
            for threads in (1, 2, 4):
                out = Path(folder) / str(threads)
                subprocess.run([*CRANK, 'build', APP, '--target', 'native', '--native-artifact', 'exe',
                                '--threads', str(threads), '-o', out], check=True, capture_output=True, timeout=120)
                program = out / host_target().program_name
                inputs = (b'', b'\r\n', *(b'k' * (BLOCK * blocks + tail)
                                          for blocks in range(1, 5) for tail in (-1, 0, 1)),
                          b'a' * (BLOCK - 1) + b'\r\n' + b'b' * (BLOCK * 4) + b'\v\x00',
                          bytes(range(256)) * 1024)
                for data in inputs:
                    path.write_bytes(data)
                    for mode in ([], ['--wide']):
                        with self.subTest(threads=threads, size=len(data), mode=mode):
                            result = subprocess.run([program, *mode, path], capture_output=True, timeout=30)
                            self.assertEqual((result.returncode, result.stdout, result.stderr),
                                             (0, reference(data), b''))
                path.unlink()
                for args, diagnostic in (([], b'usage:'), ([path], b'no such file'),
                                         ([path, path], b'usage:'), (['--wide', path, path], b'usage:')):
                    with self.subTest(threads=threads, arguments=args):
                        result = subprocess.run([program, *args], capture_output=True, timeout=30)
                        self.assertEqual((result.returncode, result.stdout), (1, b''))
                        self.assertIn(diagnostic, result.stderr.lower())
                literal_flag = Path(folder) / '--wide'
                literal_flag.write_bytes(b'old invocation')
                result = subprocess.run([program, '--wide'], cwd=folder, capture_output=True, timeout=30)
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (0, reference(b'old invocation'), b''))

    @unittest.skipUnless(sys.platform in ('linux', 'darwin', 'win32'), 'needs native thread support')
    def test_compare_files_with_and_without_parallel_io(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work).resolve()
            probe = compare_probe(folder) if sys.platform == 'linux' and shutil.which('clang') else None
            for parallel in (False, True):
                out = folder / ('parallel' if parallel else 'sequential')
                flags = ['--threads', '2', '--parallel-io'] if parallel else ['--threads', '1']
                subprocess.run([*CRANK, 'build', APP, '--target', 'native', '--native-artifact', 'exe',
                                '--build-facts', *flags, '-o', out], check=True, capture_output=True, timeout=120)
                check_build_facts(self, out, parallel=parallel)
                program = out / host_target().program_name
                with self.subTest(parallel=parallel):
                    self.compare_inputs(program, folder)
                    if probe:
                        self.compare_fragmented(program, folder, probe)

    def compare_inputs(self, program, folder):
        left, right = folder / 'left file', folder / 'right file'
        data = bytes(range(256)) * 129
        cases = [(b'', b''), (data[:BLOCK], data[:BLOCK]), (data, data)]
        for offset in (0, BLOCK - 1, BLOCK, BLOCK + 1, 3 * BLOCK + 1):
            # Two differing bytes. Only the first offset may be reported.
            cases.append((data, data[:offset] + b'\x80\x81' + data[offset + 2:]))
            cases.append((data[:offset], data))
            cases.append((data, data[:offset]))
        for a, b in cases:
            left.write_bytes(a)
            right.write_bytes(b)
            expected = comparison(a, b)
            with self.subTest(sizes=(len(a), len(b)), expected=expected):
                result = subprocess.run([program, '--compare', left, right], capture_output=True, timeout=30)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (*expected, b''))
        for alias in (left, left.name):
            result = subprocess.run([program, '--compare', left, alias], cwd=folder, capture_output=True, timeout=30)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b'equal\n', b''))
        usage = b'usage: file_pipeline --compare LEFT RIGHT\n'
        missing = b'no such file or directory\n'
        for args, diagnostic in (([left], usage), ([left, right, right], usage), (['', right], usage),
                                 ([left, ''], usage), (['absent', right], missing), ([left, 'absent'], missing)):
            result = subprocess.run([program, '--compare', *args], cwd=folder, capture_output=True, timeout=30)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (2, b'', diagnostic), args)
        (folder / '--compare').write_bytes(data)
        result = subprocess.run([program, '--compare'], cwd=folder, capture_output=True, timeout=30)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, reference(data), b''))

    def compare_fragmented(self, program, folder, probe):
        data = bytes(range(256)) * 70
        (folder / 'left').write_bytes(data)
        (folder / 'right').write_bytes(data)
        both = [b'closed left', b'closed right']
        for right, read_error, close_error, closed, error in (
                ('absent', '', '', [b'closed left'], b'no such file or directory'),
                ('right', 'left', '', both, b'input read failed'),
                ('right', 'right', '', both, b'input read failed'),
                ('right', 'right', 'left', both, b'input read failed'),
                ('right', '', 'left', both, b'file close failed'),
                ('right', '', 'right', both, b'file close failed'),
                ('right', '', '', both, None)):
            with self.subTest(right=right, read_error=read_error, close_error=close_error):
                env = {**os.environ, 'LD_PRELOAD': str(probe), 'FAIL_READ': read_error, 'FAIL_CLOSE': close_error}
                result = subprocess.run([program, '--compare', 'left', right], cwd=folder, env=env,
                                        capture_output=True, timeout=30)
                self.assertEqual((result.returncode, result.stdout), (2, b'') if error else (0, b'equal\n'))
                self.assertCountEqual(result.stderr.splitlines(), closed + ([error] if error else []))

    @unittest.skipUnless(sys.platform == 'linux' and shutil.which('clang'), 'requires clang and LD_PRELOAD')
    def test_wide_reports_late_io_failures_and_closes_the_input_once(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / 'wide'
            subprocess.run([*CRANK, 'build', APP, '--target', 'native', '--native-artifact', 'exe',
                            '--threads', '4', '-o', out], check=True, capture_output=True, timeout=120)
            source = Path(folder) / 'fail_file_io.c'
            source.write_text(r"""#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <stdlib.h>
#include <unistd.h>

static int input = -1;
static int blocks;

ssize_t read(int fd, void *data, size_t size) {
    ssize_t (*real_read)(int, void *, size_t) = dlsym(RTLD_NEXT, "read");
    if (fd > STDERR_FILENO && size == 8192) {
        input = fd;
        if (++blocks == 8 && getenv("PIPELINE_FAIL_READ")) {
            errno = EIO;
            return -1;
        }
    }
    return real_read(fd, data, size);
}

int close(int fd) {
    int (*real_close)(int) = dlsym(RTLD_NEXT, "close");
    int status = real_close(fd);
    if (fd == input) {
        static const char message[] = "input closed\n";
        write(STDERR_FILENO, message, sizeof(message) - 1);
        if (getenv("PIPELINE_FAIL_CLOSE")) {
            errno = EIO;
            return -1;
        }
    }
    return status;
}
""")
            library = Path(folder) / 'fail_file_io.so'
            subprocess.run(['clang', '-shared', '-fPIC', source, '-o', library, '-ldl'],
                           check=True, capture_output=True, timeout=30)
            path = Path(folder) / 'input'
            # The first full batch drains before a failure in the next batch.
            data = b'a' * (7 * BLOCK - 4) + b' end'
            path.write_bytes(data)
            command = [out / host_target().program_name, '--wide', path]
            for fail_read, fail_close, diagnostic in (
                (True, False, b'input read failed'),
                (True, True, b'input read failed'),
                (False, True, b'file close failed'),
            ):
                with self.subTest(fail_read=fail_read, fail_close=fail_close):
                    env = {**os.environ, 'LD_PRELOAD': str(library)}
                    if fail_read:
                        env['PIPELINE_FAIL_READ'] = '1'
                    if fail_close:
                        env['PIPELINE_FAIL_CLOSE'] = '1'
                    result = subprocess.run(command, env=env, capture_output=True, timeout=30)
                    self.assertEqual((result.returncode, result.stdout), (1, b''))
                    self.assertEqual(result.stderr.splitlines(), [b'input closed', diagnostic])
            result = subprocess.run(command, capture_output=True, timeout=30)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, reference(data), b''))

    @unittest.skipUnless(sys.platform == 'linux' and Path('/proc/self/task').is_dir(),
                         'requires Linux process thread information')
    def test_wide_fifo_completes_short_reads_and_starts_four_participants(self):
        import array
        import fcntl
        import select
        import termios

        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / 'wide'
            subprocess.run([*CRANK, 'build', APP, '--target', 'native', '--native-artifact', 'exe',
                            '--threads', '4', '-o', out], check=True, capture_output=True, timeout=120)
            fifo = Path(folder) / 'pipe'
            os.mkfifo(fifo)
            data = b'a' * (4 * BLOCK - 2) + b'\r\n'
            writer = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
            try:
                with subprocess.Popen([out / host_target().program_name, '--wide', fifo],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) as program:
                    deadline = time.monotonic() + 10

                    def wait_until(condition, message):
                        while not condition():
                            self.assertIsNone(program.poll())
                            self.assertLess(time.monotonic(), deadline, message)
                            time.sleep(0.005)

                    def consumed():
                        pending = array.array('i', [0])
                        fcntl.ioctl(writer, termios.FIONREAD, pending)
                        return pending[0] == 0

                    try:
                        os.write(writer, data[:1])
                        wait_until(consumed, 'initial short read did not complete')
                        offset = 1
                        while offset < len(data):
                            _, writable, _ = select.select([], [writer], [], max(0, deadline - time.monotonic()))
                            self.assertTrue(writable, 'pipeline stopped reading before the batch filled')
                            offset += os.write(writer, data[offset:])
                        tasks = Path(f'/proc/{program.pid}/task')
                        wait_until(lambda: len(list(tasks.iterdir())) == 4, 'four-participant pool did not start')
                        os.close(writer)
                        writer = None
                        stdout, stderr = program.communicate(timeout=10)
                        self.assertEqual((program.returncode, stdout, stderr), (0, reference(data), b''))
                    finally:
                        if program.poll() is None:
                            program.kill()
            finally:
                if writer is not None:
                    os.close(writer)
