"""A file stays on the caller while bounded groups scan it."""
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


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / 'applications/file_pipeline/main.crk'
CRANK = [sys.executable, ROOT / 'crank']
BLOCK = 8192


def reference(data):
    words = data.split()
    longest = max(map(len, words), default=0)
    lines = data.count(b'\n')
    return f'bytes {len(data)} lines {lines} words {len(words)} longest {longest}\n'.encode()


class FilePipelineTests(unittest.TestCase):
    def test_scans_run_beside_one_another_without_file_tasks(self):
        report = json.loads(subprocess.check_output([*CRANK, 'effects', APP], timeout=60))
        expected = [(function, task, 'pool', [peer for peer in group if peer != task])
                    for function, group in [('pair', 'ab'), ('trio', 'abc'), ('quartet', 'abcd')] for task in group]
        self.assertEqual([(t['function'], t['task'], t['runs'], t['beside']) for t in report['tasks']], expected)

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
