"""One cooperative budget for the full input, including a final short write."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.native_build import host_target
from crank_lang.interpreter import os_dirs
from tests.program_runs import Interpreted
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

// Link a prepared regular file at a precise transfer boundary. Use the
// number of bytes accepted by write, including a partial host write.
static void signal_at(const char *variable, long count) {
    const char *at = getenv(variable);
    if (at && count == atol(at)) {
        int saved = errno;
        if (link("signal-source", "stop") && errno != EEXIST) abort();
        errno = saved;
    }
}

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
    if (n > 0) {
        consumed += n;
        signal_at("SIGNAL_AFTER_READ", consumed);
    }
    return n;
}

static int pipeline_input(int fd) { return same(fd, "src"); }
#include "pipeline-clock-read.h"

ssize_t write(int fd, const void *data, size_t size) {
    ssize_t (*next)(int, const void *, size_t) = dlsym(RTLD_NEXT, "write");
    ssize_t n = next(fd, data, size);
    if (n > 0 && getenv("SIGNAL_AFTER_WRITE") && same(fd, "out.part")) {
        signal_at("SIGNAL_AFTER_WRITE", lseek(fd, 0, SEEK_CUR));
    }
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

    def test_cleanup_failure_keeps_the_first_error_and_explains_a_blocked_retry(self):
        program = Interpreted(APP, 200_000)
        self.source.write_bytes(b'new')
        self.out.write_bytes(b'old')
        for flags in ((), ('--progress',)):
            with self.subTest(flags=flags):
                with patch.object(os_dirs, 'change', return_value=os_dirs.DENIED) as cleanup:
                    result = program.run((*flags, '0', 'src', 'out'), folder=self.folder)
                cleanup.assert_called_once()
                self.assertEqual(cleanup.call_args.args[1:], (b'out.part', 1))
                error = b'deadline exceeded\n'
                if flags:
                    error += (b'before dispatch, 0 bytes in completed writes, destination unchanged\n'
                              b'could not remove the .part file (permission denied)\n')
                self.assertEqual(result, (2, b'', error))
                self.assertEqual(self.part.read_bytes(), b'')
                self.assertEqual(self.out.read_bytes(), b'old')
                self.assertEqual(program.run(('60000', 'src', 'out'), folder=self.folder),
                                 (2, b'', b'file already exists\n'))
                self.part.unlink()
        # A missing staging file leaves no obstacle to a retry.
        def already_gone(root, path, kind):
            self.part.unlink()
            return os_dirs.NOT_FOUND

        with patch.object(os_dirs, 'change', side_effect=already_gone):
            self.assertEqual(program.run(('--progress', '0', 'src', 'out'), folder=self.folder),
                             (2, b'', b'deadline exceeded\nbefore dispatch, 0 bytes in completed writes, destination unchanged\n'))
        self.assertEqual(program.run(('60000', 'src', 'out'), folder=self.folder), (0, b'copied 3\n', b''))
        self.assertEqual(self.out.read_bytes(), b'new')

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

            marker = self.folder / 'stop'
            marker.write_bytes(b'keep me')
            self.out.write_bytes(b'old')
            run = self.execute([*CRANK, 'run', '--backend', backend, APP, '--', '--progress',
                                '--cancel-file', 'stop', '60000', 'src', 'out'])
            self.assertEqual((run.returncode, run.stdout), (2, b''), run.stderr)
            self.assertIn(b'task cancelled', run.stderr)
            self.assertIn(b'cancellation file, 0 bytes in completed writes', run.stderr)
            self.assertEqual(self.out.read_bytes(), b'old')
            self.assertEqual(marker.read_bytes(), b'keep me')
            self.assertFalse(self.part.exists())

    @unittest.skipUnless(sys.platform == 'linux' and shutil.which('clang'), 'needs clang and LD_PRELOAD')
    def test_transfer_boundaries_and_partial_effects(self):
        build = self.folder / 'build'
        self.execute([*CRANK, 'build', APP, '--target', 'native', '--native-artifact', 'exe',
                      '-o', build], check=True)
        program = build / host_target().program_name
        clock = self.folder / 'clock.so'
        self.execute(['clang', '-shared', '-fPIC', '-I', ROOT / 'tests/support', '-x', 'c', '-', '-o', clock, '-ldl'],
                     input=CLOCK.encode(), check=True)
        stopper = build_stopper(self.folder)
        payload = bytes(range(256)) * 64 + b'x' * 19
        size = len(payload)
        self.source.write_bytes(payload)
        deadline = b'deadline exceeded'
        closed = b'file close failed'
        # STOP=full:2 accepts 4096 then 2048 bytes of the second block
        # before ENOSPC. A live deadline can stop either retry. Only the
        # first block counts as complete regardless of the staged prefix.
        # With enough time, the write fault wins over a close fault.
        for budget, stop, fail, read, staged, diagnostic, phase, complete in (
                (0, 'short:99', '', 0, 0, deadline, 'before dispatch', 0),
                (1, 'short:99', '', 512, 0, deadline, 'read', 0),
                (8192, 'short:99', '', 8192, 0, deadline, 'write', 0),
                (8193, 'short:99', '', 8192, 8192, deadline, 'deadline check', 8192),
                (16385, 'short:99', '', 8704, 8192, deadline, 'read', 8192),
                (2 * size, 'short:99', 'WRITER', size, size, deadline, 'deadline check', size),
                (24577, 'full:2', 'SOURCE', 16384, 12288, deadline, 'write', 8192),
                (28673, 'full:2', 'SOURCE', 16384, 14336, deadline, 'write', 8192),
                (30721, 'full:2', 'SOURCE', 16384, 14336, b'file write failed', 'write', 8192),
                (60000, 'error:4', 'WRITER', size, size, b'file sync failed', 'publication', size),
                (60000, 'short:99', 'SOURCE', size, size, closed, 'source close', size),
                (60000, 'short:99', 'WRITER', size, size, closed, 'publication', size),
                (60000, 'short:1', '', size, size, None, '', size)):
            env = {**os.environ, 'LD_PRELOAD': f'{clock}:{stopper}', 'STOP': stop}
            if fail:
                env['PIPELINE_FAIL_' + fail + '_CLOSE'] = '1'
            for fallback in (False, True):
                if fallback:
                    env['PIPELINE_NO_NOWAIT'] = '1'
                else:
                    env.pop('PIPELINE_NO_NOWAIT', None)
                for flags in ([], ['--progress']):
                    with self.subTest(fallback=fallback, budget=budget, stop=stop, fail=fail, flags=flags):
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

        (self.folder / 'signal-source').write_bytes(b'cancel')
        marker = self.folder / 'stop'
        cancelled = b'task cancelled'
        # Stop between short reads, before the first write, after a full
        # block and after a final short block. Also exercise competing faults.
        for operation, at, stop, budget, read, staged, why, phase, complete in (
                ('READ', 512, 'short:99', 60000, 512, 0, cancelled, 'cancellation file', 0),
                ('READ', 512, 'short:99', 512, 512, 0, deadline, 'deadline check', 0),
                ('READ', 8192, 'short:99', 60000, 8192, 0, cancelled, 'cancellation file', 0),
                ('READ', 8704, 'short:99', 60000, 8704, 8192, cancelled, 'cancellation file', 8192),
                ('WRITE', 8192, 'short:99', 60000, 8192, 8192, cancelled, 'cancellation file', 8192),
                ('WRITE', size, 'short:99', 60000, size, size, cancelled, 'cancellation file', size),
                ('WRITE', 8192, 'short:99', 16384, 8192, 8192, deadline, 'deadline check', 8192),
                ('WRITE', 12288, 'full:2', 60000, 16384, 14336, b'file write failed', 'write', 8192)):
            with self.subTest(operation=operation, at=at, budget=budget, stop=stop):
                self.out.write_bytes(b'old')
                env = {**os.environ, 'LD_PRELOAD': f'{clock}:{stopper}', 'STOP': stop,
                       'SIGNAL_AFTER_' + operation: str(at)}
                run = self.execute([program, '--progress', '--cancel-file', 'stop',
                                    str(budget), 'src', 'out'], env=env)
                self.assertEqual((run.returncode, run.stdout), (2, b''), run.stderr)
                self.assertEqual(run.stderr.splitlines(), [
                    f'read {read}'.encode(), f'staged {staged}'.encode(), why,
                    f'{phase}, {complete} bytes in completed writes, destination unchanged'.encode()])
                self.assertEqual(self.out.read_bytes(), b'old')
                self.assertFalse(self.part.exists())
                self.assertEqual(marker.read_bytes(), b'cancel')
                marker.unlink()

        for bad in ('src', 'out', 'out.part', '../stop', ''):
            run = self.execute([program, '--cancel-file', bad, '60000', 'src', 'out'])
            self.assertEqual((run.returncode, run.stdout), (2, b''), run.stderr)
            self.assertEqual(self.out.read_bytes(), b'old')
            self.assertFalse(self.part.exists())

        for data in (b'', payload[:8192]):
            self.source.write_bytes(data)
            run = self.execute([program, '--cancel-file', 'stop', '60000', 'src', 'out'])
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
