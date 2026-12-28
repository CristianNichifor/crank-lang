"""One cooperative budget for the full input, including a final short write."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target
from tests.stop_at_write import build_stopper


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / 'applications/file_pipeline/timed_copy.crk'
CRANK = [sys.executable, ROOT / 'crank']


# This sequential program spends one virtual millisecond per byte
# read or accepted by the staging file. Observe both positions before
# the application discards the temporary file. No timing sleeps.
CLOCK = r"""
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

static long consumed;

static int same(int fd, const char *path) {
    struct stat item, expected;
    return fd > 2 && !fstat(fd, &item) && !stat(path, &expected) &&
        item.st_ino == expected.st_ino && item.st_dev == expected.st_dev;
}

int clock_gettime(clockid_t id, struct timespec *out) {
    if (id == CLOCK_MONOTONIC) {
        struct stat staged;
        long ms = consumed + (stat("out.part", &staged) ? 0 : staged.st_size);
        *out = (struct timespec){10 + ms / 1000, (ms % 1000) * 1000000};
        return 0;
    }
    int (*next)(clockid_t, struct timespec *) = dlsym(RTLD_NEXT, "clock_gettime");
    return next(id, out);
}

ssize_t read(int fd, void *data, size_t size) {
    ssize_t (*next)(int, void *, size_t) = dlsym(RTLD_NEXT, "read");
    if (!same(fd, "src")) return next(fd, data, size);
    ssize_t n = next(fd, data, size > 512 ? 512 : size);
    if (n > 0) consumed += n;
    return n;
}

int close(int fd) {
    int (*next)(int) = dlsym(RTLD_NEXT, "close");
    int source = same(fd, "src"), target = same(fd, "out.part");
    if (source || target) {
        fprintf(stderr, "%s %lld\n", source ? "read" : "staged", (long long)lseek(fd, 0, SEEK_CUR));
    }
    int status = next(fd);
    if ((source && getenv("PIPELINE_FAIL_SOURCE_CLOSE")) || (target && getenv("PIPELINE_FAIL_WRITER_CLOSE"))) {
        errno = EIO;
        return -1;
    }
    return status;
}
"""


class TimedCopyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.source = self.folder / 'src'
        self.out = self.folder / 'out'
        self.part = self.folder / 'out.part'

    def execute(self, command, **kwargs):
        return subprocess.run(command, cwd=self.folder, capture_output=True, timeout=120, **kwargs)

    def test_deadline_and_replace_on_interpreter_and_native(self):
        self.check_deadline_and_replace(('interpreter', 'native'))

    def test_deadline_and_replace_on_wasm(self):
        self.check_deadline_and_replace(('wasm', 'direct-wasm'))

    def check_deadline_and_replace(self, backends):
        payload = b'\x00\xff\nend'
        self.source.write_bytes(payload)
        for backend in backends:
            for budget in ('0', '60000'):
                with self.subTest(backend=backend, budget=budget):
                    self.out.write_bytes(b'old')
                    run = self.execute([*CRANK, 'run', '--backend', backend, APP, '--', budget, 'src', 'out'])
                    if budget == '0':
                        self.assertEqual((run.returncode, run.stdout), (2, b''), run.stderr)
                        self.assertIn(b'deadline exceeded', run.stderr)
                        self.assertEqual(self.out.read_bytes(), b'old')
                    else:
                        self.assertEqual((run.returncode, run.stdout), (0, b'copied 6\n'), run.stderr)
                        self.assertEqual(self.out.read_bytes(), payload)
                    self.assertFalse(self.part.exists())
                    self.assertEqual(self.source.read_bytes(), payload)

    @unittest.skipUnless(sys.platform == 'linux' and shutil.which('clang'), 'needs clang and LD_PRELOAD')
    def test_transfer_boundaries_and_partial_effects(self):
        build = self.folder / 'build'
        self.execute([*CRANK, 'build', APP, '--target', 'native', '--native-artifact', 'exe',
                      '-o', build], check=True)
        program = build / host_target().program_name
        clock = self.folder / 'clock.so'
        self.execute(['clang', '-shared', '-fPIC', '-x', 'c', '-', '-o', clock, '-ldl'],
                     input=CLOCK.encode(), check=True)
        stopper = build_stopper(self.folder)
        payload = bytes(range(256)) * 64 + b'x' * 19
        size = len(payload)
        self.source.write_bytes(payload)
        deadline = b'deadline exceeded'
        closed = b'file close failed'
        # STOP=full:2 accepts 4096 then 2048 bytes of the second block
        # before ENOSPC. The app must report that fault even if the
        # deadline passed inside the write and cleanup also fails.
        for budget, stop, fail, read, staged, diagnostic, phase, complete in (
                (0, 'short:99', '', 0, 0, deadline, 'before dispatch', 0),
                (1, 'short:99', '', 512, 0, deadline, 'read', 0),
                (8192, 'short:99', '', 8192, 0, deadline, 'write', 0),
                (8193, 'short:99', '', 8192, 8192, deadline, 'deadline check', 8192),
                (16385, 'short:99', '', 8704, 8192, deadline, 'read', 8192),
                (2 * size, 'short:99', 'WRITER', size, size, deadline, 'deadline check', size),
                (24577, 'full:2', 'SOURCE', 16384, 14336, b'file write failed', 'write', 8192),
                (60000, 'error:4', 'WRITER', size, size, b'file sync failed', 'publication', size),
                (60000, 'short:99', 'SOURCE', size, size, closed, 'source close', size),
                (60000, 'short:99', 'WRITER', size, size, closed, 'publication', size),
                (60000, 'short:1', '', size, size, None, '', size)):
            env = {**os.environ, 'LD_PRELOAD': f'{clock}:{stopper}', 'STOP': stop}
            if fail:
                env['PIPELINE_FAIL_' + fail + '_CLOSE'] = '1'
            for flags in ([], ['--progress']):
                with self.subTest(budget=budget, stop=stop, fail=fail, flags=flags):
                    self.out.write_bytes(b'old')
                    run = self.execute([program, *flags, str(budget), 'src', 'out'], env=env)
                    expected = (2, b'') if diagnostic else (0, f'copied {size}\n'.encode())
                    self.assertEqual((run.returncode, run.stdout), expected, run.stderr)
                    trace = [f'read {read}'.encode(), f'staged {staged}'.encode()]
                    if diagnostic:
                        trace.append(diagnostic)
                        if flags:
                            trace.append(f'{phase}, {complete} bytes in completed writes, destination unchanged'.encode())
                    self.assertEqual(run.stderr.splitlines(), trace)
                    self.assertEqual(self.out.read_bytes(), b'old' if diagnostic else payload)
                    self.assertFalse(self.part.exists())
                    self.assertEqual(self.source.read_bytes(), payload)

        for data in (b'', payload[:8192]):
            self.source.write_bytes(data)
            run = self.execute([program, '60000', 'src', 'out'])
            self.assertEqual((run.returncode, run.stdout, run.stderr),
                             (0, f'copied {len(data)}\n'.encode(), b''))
            self.assertEqual(self.out.read_bytes(), data)
            self.assertFalse(self.part.exists())

        self.out.write_bytes(b'old')
        self.part.write_bytes(b'somebody else')
        run = self.execute([program, '--progress', '60000', 'src', 'out'])
        self.assertEqual((run.returncode, run.stdout), (2, b''), run.stderr)
        self.assertEqual(run.stderr.splitlines(), [b'file already exists',
                                                   b'open, 0 bytes in completed writes, destination unchanged'])
        for args in (['60000', 'src', 'out'], ['1', 'src', '../outside'], ['1', 'src', 'out', 'extra']):
            run = self.execute([program, *args])
            self.assertEqual((run.returncode, run.stdout), (2, b''), run.stderr)
            self.assertEqual(self.part.read_bytes(), b'somebody else')
            self.assertEqual(self.out.read_bytes(), b'old')
