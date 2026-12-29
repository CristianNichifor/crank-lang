"""Private cancellation wake/read prototype, with no scheduler integration."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend
from tools.checks.conformance import checked


ROOT = Path(__file__).resolve().parents[1]
HEADER = ROOT / 'runtime/c/c_cancel_file_read.h'

HARNESS = r'''
#ifdef __APPLE__
#define _DARWIN_C_SOURCE 1
#else
#define _POSIX_C_SOURCE 200809L
#endif
#include <assert.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <sys/resource.h>
#include <time.h>
#include <unistd.h>

/* Observe the reader reaching the real poll, without a production hook. */
static atomic_int polling, first_timeout, latest_timeout;
static int fake_clock_enabled, expire_after_ready;
static struct timespec fake_clock;
static int observed_poll(struct pollfd *waits, nfds_t length, int timeout) {
    if (length == 2 && timeout != 0) {
        if (timeout > 0) {
            int unset = 0;
            atomic_compare_exchange_strong(&first_timeout, &unset, timeout);
            atomic_store(&latest_timeout, timeout);
        }
        atomic_fetch_add(&polling, 1);
    }
    int ready = poll(waits, length, timeout);
    if (expire_after_ready && length == 2 && ready > 0) ++fake_clock.tv_sec;
    return ready;
}

/* Deterministic arithmetic checks, then use the real monotonic clock. */
static int observed_clock(clockid_t clock, struct timespec *value) {
    if (fake_clock_enabled && clock == CLOCK_MONOTONIC) {
        *value = fake_clock;
        return 0;
    }
    return clock_gettime(clock, value);
}
#if defined(__APPLE__) || defined(UNI_CANCEL_TEST_PIPE)
/* Force partial setup failure by closing the second endpoint immediately. */
static int fail_setup, first_end;
static int observed_pipe(int ends[2]) {
    int result = pipe(ends);
    if (!result && fail_setup) {
        first_end = ends[0];
        assert(close(ends[1]) == 0);
    }
    return result;
}
#define pipe observed_pipe
#endif
#define poll observed_poll
#define clock_gettime observed_clock
#include "c_cancel_file_read.h"
#undef pipe
#undef poll
#undef clock_gettime

static void pause_ms(long ms) {
    struct timespec span = {ms / 1000, (ms % 1000) * 1000000};
    while (nanosleep(&span, &span) < 0 && errno == EINTR) {}
}

static long elapsed_ms(struct timespec start, struct timespec end) {
    return (end.tv_sec - start.tv_sec) * 1000 + (end.tv_nsec - start.tv_nsec) / 1000000;
}

struct reading {
    uni_cancel_read_wake *wake;
    int file, result;
    const struct timespec *deadline;
    atomic_int done;
    uint8_t bytes[2];
};

static void *blocked_read(void *arg) {
    struct reading *reading = arg;
    reading->result = uni_cancel_file_read_until(reading->wake, reading->file, reading->bytes, 1, reading->deadline);
    atomic_store(&reading->done, 1);
    return NULL;
}

static void interrupt_wait(int signal) { (void)signal; }

static void cancellation_in_flight(void) {
    int pipe_ends[2], second_pipe[2];
    assert(pipe(pipe_ends) == 0);
    assert(pipe(second_pipe) == 0);
    uni_cancel_read_wake wake;
    assert(uni_cancel_read_open(&wake) == 0);
    int wake_fd = wake.descriptor;
    assert(fcntl(wake_fd, F_GETFD) & FD_CLOEXEC);
    assert(fcntl(wake_fd, F_GETFL) & O_NONBLOCK);

    struct reading reading = {.wake = &wake, .file = pipe_ends[0], .bytes = {42, 43}};
    struct reading second = {.wake = &wake, .file = second_pipe[0], .bytes = {44, 45}};
    pthread_t thread, other;
    struct sigaction action = {.sa_handler = interrupt_wait};
    assert(sigemptyset(&action.sa_mask) == 0);
    assert(sigaction(SIGUSR1, &action, NULL) == 0);
    /* Both reader threads inherit the launcher signal mask. The two
       interruption checks below need this signal to reach the reader. */
    sigset_t interrupts;
    assert(sigemptyset(&interrupts) == 0);
    assert(sigaddset(&interrupts, SIGUSR1) == 0);
    assert(pthread_sigmask(SIG_UNBLOCK, &interrupts, NULL) == 0);
    atomic_store(&polling, 0);
    assert(pthread_create(&thread, NULL, blocked_read, &reading) == 0);
    assert(pthread_create(&other, NULL, blocked_read, &second) == 0);
    for (int i = 0; i < 1000 && atomic_load(&polling) < 2; ++i) pause_ms(1);
    assert(atomic_load(&polling) >= 2);
    pause_ms(20);
    assert(!atomic_load(&reading.done) && !atomic_load(&second.done));
    /* A signal interrupting a wait must return to the cancellation-aware poll. */
    for (int i = 0; i < 100 && atomic_load(&polling) < 3; ++i) {
        assert(pthread_kill(thread, SIGUSR1) == 0);
        pause_ms(1);
    }
    assert(atomic_load(&polling) >= 3);
    struct timespec start, end;
    assert(clock_gettime(CLOCK_MONOTONIC, &start) == 0);
    assert(uni_cancel_read_signal(&wake) == 0);
    assert(pthread_join(thread, NULL) == 0);
    assert(pthread_join(other, NULL) == 0);
    assert(clock_gettime(CLOCK_MONOTONIC, &end) == 0);
    assert(elapsed_ms(start, end) < 1000);
    assert(reading.result == UNI_CANCEL_READ_CANCELLED);
    assert(reading.bytes[0] == 42 && reading.bytes[1] == 43);
    assert(second.result == UNI_CANCEL_READ_CANCELLED);
    assert(second.bytes[0] == 44 && second.bytes[1] == 45);

    /* Cancellation stays visible and takes precedence over ready data. */
    assert(uni_cancel_read_signal(&wake) == 0);
    assert(write(pipe_ends[1], "x", 1) == 1);
    assert(uni_cancel_file_read(&wake, pipe_ends[0], reading.bytes, 1) == UNI_CANCEL_READ_CANCELLED);
    assert(uni_cancel_file_read(&wake, pipe_ends[0], reading.bytes, 0) == UNI_CANCEL_READ_CANCELLED);
    assert(reading.bytes[0] == 42);
    assert(read(pipe_ends[0], reading.bytes, 1) == 1 && reading.bytes[0] == 'x');

    uni_cancel_read_close(&wake);
    assert(wake.descriptor == -1);
    assert(fcntl(wake_fd, F_GETFD) < 0 && errno == EBADF);
    uni_cancel_read_close(&wake);
    assert(uni_cancel_read_signal(&wake) == -1);
    assert(fcntl(pipe_ends[0], F_GETFD) >= 0);  /* borrowed file remains open */
    close(pipe_ends[0]);
    close(pipe_ends[1]);
    close(second_pipe[0]);
    close(second_pipe[1]);
}

static void data_and_eof(void) {
    int pipe_ends[2];
    assert(pipe(pipe_ends) == 0);
    uni_cancel_read_wake wake;
    assert(uni_cancel_read_open(&wake) == 0);
    uint8_t bytes[] = {41, 42, 43};
    assert(uni_cancel_file_read(&wake, pipe_ends[0], bytes, 0) == 0);
    assert(write(pipe_ends[1], "ab", 2) == 2);
    assert(uni_cancel_file_read(&wake, pipe_ends[0], bytes, 1) == 1);
    assert(bytes[0] == 'a' && bytes[1] == 42 && bytes[2] == 43);
    close(pipe_ends[1]);
    assert(uni_cancel_file_read(&wake, pipe_ends[0], bytes, 2) == 1);
    assert(bytes[0] == 'b' && bytes[1] == 42);
    assert(uni_cancel_file_read(&wake, pipe_ends[0], bytes, 2) == 0);
    assert(bytes[0] == 'b' && bytes[1] == 42 && bytes[2] == 43);
    assert(uni_cancel_file_read(&wake, -1, bytes, 1) == UNI_CANCEL_READ_FAILED);
    close(pipe_ends[0]);
    assert(uni_cancel_file_read(&wake, pipe_ends[0], bytes, 1) == UNI_CANCEL_READ_FAILED);
    int directory = open(".", O_RDONLY);
    assert(directory >= 0);
    assert(uni_cancel_file_read(&wake, directory, bytes, 1) == UNI_CANCEL_READ_FAILED);
    close(directory);
    uni_cancel_read_close(&wake);
}

static void regular_file_read(void) {
    FILE *file = tmpfile();
    assert(file != NULL);
    int fd = fileno(file);
    assert(write(fd, "abc", 3) == 3);
    assert(lseek(fd, 0, SEEK_SET) == 0);
    uni_cancel_read_wake wake;
    assert(uni_cancel_read_open(&wake) == 0);
    uint8_t bytes[2] = {41, 42};
    assert(uni_cancel_file_read(&wake, fd, bytes, 1) == 1 && bytes[0] == 'a' && bytes[1] == 42);
    assert(uni_cancel_read_signal(&wake) == 0);
    assert(uni_cancel_file_read(&wake, fd, bytes, 2) == UNI_CANCEL_READ_CANCELLED);
    assert(lseek(fd, 0, SEEK_CUR) == 1);
    uni_cancel_read_close(&wake);
    assert(read(fd, bytes, 2) == 2 && bytes[0] == 'b' && bytes[1] == 'c');
    assert(fclose(file) == 0);
}

static struct timespec after_ms(struct timespec now, long ms) {
    now.tv_sec += ms / 1000;
    now.tv_nsec += (ms % 1000) * 1000000;
    if (now.tv_nsec >= 1000000000L) { ++now.tv_sec; now.tv_nsec -= 1000000000L; }
    return now;
}

static void deadline_arithmetic(void) {
    int timeout;
    fake_clock_enabled = 1;
    fake_clock = (struct timespec){12, 999999999};
    struct timespec deadline = {13, 0};
    assert(uni_cancel_read_remaining(NULL, &timeout) == 0 && timeout == -1);
    assert(uni_cancel_read_remaining(&deadline, &timeout) == 0 && timeout == 1);
    deadline.tv_nsec = 1000000;
    assert(uni_cancel_read_remaining(&deadline, &timeout) == 0 && timeout == 2);
    deadline = fake_clock;
    assert(uni_cancel_read_remaining(&deadline, &timeout) == 0 && timeout == 0);
    --deadline.tv_sec;
    assert(uni_cancel_read_remaining(&deadline, &timeout) == 0 && timeout == 0);
    deadline = (struct timespec){fake_clock.tv_sec + INT_MAX / 1000 + 2, 0};
    assert(uni_cancel_read_remaining(&deadline, &timeout) == 0 && timeout == INT_MAX);
    deadline.tv_nsec = 1000000000L;
    assert(uni_cancel_read_remaining(&deadline, &timeout) == -1);
    deadline = (struct timespec){-1, 0};
    assert(uni_cancel_read_remaining(&deadline, &timeout) == -1);
    fake_clock_enabled = 0;
}

static void deadline_after_readiness(void) {
    int ends[2];
    assert(pipe(ends) == 0);
    uni_cancel_read_wake wake;
    assert(uni_cancel_read_open(&wake) == 0);
    assert(write(ends[1], "z", 1) == 1);
    uint8_t bytes[2] = {42, 43};
    fake_clock_enabled = 1;
    fake_clock = (struct timespec){12, 0};
    struct timespec deadline = {13, 0};
    expire_after_ready = 1;
    assert(uni_cancel_file_read_until(&wake, ends[0], bytes, 1, &deadline) == UNI_CANCEL_READ_DEADLINE);
    expire_after_ready = 0;
    fake_clock_enabled = 0;
    assert(bytes[0] == 42 && bytes[1] == 43);
    assert(read(ends[0], bytes, 1) == 1 && bytes[0] == 'z');
    uni_cancel_read_close(&wake);
    close(ends[0]);
    close(ends[1]);
}

static void deadline_and_interrupts(void) {
    int ends[2];
    assert(pipe(ends) == 0);
    uni_cancel_read_wake wake;
    assert(uni_cancel_read_open(&wake) == 0);
    struct timespec start, end;
    assert(clock_gettime(CLOCK_MONOTONIC, &start) == 0);
    struct timespec deadline = after_ms(start, 250);
    struct reading reading = {.wake = &wake, .file = ends[0], .deadline = &deadline, .bytes = {42, 43}};
    pthread_t thread;
    atomic_store(&polling, 0);
    atomic_store(&first_timeout, 0);
    atomic_store(&latest_timeout, 0);
    assert(pthread_create(&thread, NULL, blocked_read, &reading) == 0);
    for (int i = 0; i < 100 && !atomic_load(&polling); ++i) pause_ms(1);
    assert(atomic_load(&polling));
    pause_ms(20);
    assert(!atomic_load(&reading.done));
    for (int i = 0; i < 100 && atomic_load(&polling) < 2; ++i) {
        assert(!atomic_load(&reading.done));
        assert(pthread_kill(thread, SIGUSR1) == 0);
        pause_ms(1);
    }
    assert(atomic_load(&polling) >= 2);
    assert(atomic_load(&latest_timeout) < atomic_load(&first_timeout));
    assert(pthread_join(thread, NULL) == 0);
    assert(clock_gettime(CLOCK_MONOTONIC, &end) == 0);
    assert(end.tv_sec > deadline.tv_sec || (end.tv_sec == deadline.tv_sec && end.tv_nsec >= deadline.tv_nsec));
    assert(elapsed_ms(start, end) < 1000);
    assert(reading.result == UNI_CANCEL_READ_DEADLINE);
    assert(reading.bytes[0] == 42 && reading.bytes[1] == 43);

    /* Expiry wins over ready data, and an observed cancel wins over both. */
    assert(write(ends[1], "x", 1) == 1);
    assert(uni_cancel_file_read_until(&wake, ends[0], reading.bytes, 1, &deadline) == UNI_CANCEL_READ_DEADLINE);
    assert(uni_cancel_file_read_until(&wake, ends[0], reading.bytes, 0, &deadline) == UNI_CANCEL_READ_DEADLINE);
    assert(uni_cancel_read_signal(&wake) == 0);
    assert(uni_cancel_file_read_until(&wake, ends[0], reading.bytes, 1, &deadline) == UNI_CANCEL_READ_CANCELLED);
    assert(reading.bytes[0] == 42 && reading.bytes[1] == 43);
    assert(read(ends[0], reading.bytes, 1) == 1 && reading.bytes[0] == 'x');
    uni_cancel_read_close(&wake);
    close(ends[0]);
    close(ends[1]);
}

static void deadline_ready_or_cancel(int cancel) {
    int ends[2];
    assert(pipe(ends) == 0);
    uni_cancel_read_wake wake;
    assert(uni_cancel_read_open(&wake) == 0);
    struct timespec start;
    assert(clock_gettime(CLOCK_MONOTONIC, &start) == 0);
    struct timespec deadline = after_ms(start, 2000);
    struct reading reading = {.wake = &wake, .file = ends[0], .deadline = &deadline, .bytes = {42, 43}};
    pthread_t thread;
    atomic_store(&polling, 0);
    assert(pthread_create(&thread, NULL, blocked_read, &reading) == 0);
    for (int i = 0; i < 1000 && !atomic_load(&polling); ++i) pause_ms(1);
    assert(atomic_load(&polling));
    assert(!atomic_load(&reading.done));
    if (cancel) assert(uni_cancel_read_signal(&wake) == 0);
    else assert(write(ends[1], "y", 1) == 1);
    assert(pthread_join(thread, NULL) == 0);
    if (cancel) {
        assert(reading.result == UNI_CANCEL_READ_CANCELLED);
        assert(reading.bytes[0] == 42);
    } else {
        assert(reading.result == 1 && reading.bytes[0] == 'y');
        close(ends[1]);
        ends[1] = -1;
        assert(uni_cancel_file_read_until(&wake, ends[0], reading.bytes, 1, &deadline) == 0);
    }
    assert(reading.bytes[1] == 43);
    uni_cancel_read_close(&wake);
    close(ends[0]);
    if (ends[1] >= 0) close(ends[1]);
}

static void lifetime_errors(void) {
    uni_cancel_read_wake wake;
#ifdef UNI_CANCEL_PIPE_WAKE
    fail_setup = 1;
    assert(uni_cancel_read_open(&wake) == -1);
    assert(wake.descriptor == -1 && wake.writer == -1);
    assert(fcntl(first_end, F_GETFD) < 0 && errno == EBADF);
    fail_setup = 0;
#endif
#ifdef __linux__
    /* Force creation failure without exhausting the machine's descriptors. */
    struct rlimit original, limited;
    assert(getrlimit(RLIMIT_NOFILE, &original) == 0);
    limited = original;
    limited.rlim_cur = 0;
    assert(setrlimit(RLIMIT_NOFILE, &limited) == 0);
    assert(uni_cancel_read_open(&wake) == -1);
    assert(wake.descriptor == -1);
    uni_cancel_read_close(&wake);
    assert(setrlimit(RLIMIT_NOFILE, &original) == 0);
#endif

    /* Repeated lifetimes cannot consume resources or clear cancellation. */
    for (int i = 0; i < 100; ++i) {
        assert(uni_cancel_read_open(&wake) == 0);
        int fd = wake.descriptor;
#ifdef UNI_CANCEL_PIPE_WAKE
        int writer = wake.writer;
        assert(fcntl(writer, F_GETFD) & FD_CLOEXEC);
        assert(fcntl(writer, F_GETFL) & O_NONBLOCK);
        uint8_t bytes[512] = {0};
        assert(uni_cancel_file_read(&wake, writer, bytes, 1) == UNI_CANCEL_READ_FAILED);
        if (!i) {
            while (write(writer, bytes, sizeof bytes) > 0) {}
            while (write(writer, bytes, 1) > 0) {}
            assert(errno == EAGAIN);
        }
#else
        assert(eventfd_write(fd, UINT64_MAX - 1) == 0);
#endif
        assert(uni_cancel_read_signal(&wake) == 0);  /* full counter is already signalled */
        uni_cancel_read_close(&wake);
        assert(fcntl(fd, F_GETFD) < 0 && errno == EBADF);
#ifdef UNI_CANCEL_PIPE_WAKE
        assert(wake.writer == -1 && fcntl(writer, F_GETFD) < 0 && errno == EBADF);
#endif
    }
}

int main(void) {
    cancellation_in_flight();
    data_and_eof();
    regular_file_read();
    deadline_arithmetic();
    deadline_after_readiness();
    deadline_and_interrupts();
    deadline_ready_or_cancel(0);
    deadline_ready_or_cancel(1);
    lifetime_errors();
    return 0;
}
'''


class CancelFileReadTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'linux', 'Linux FIFO hangup and reconnect')
    def test_idle_writer_reopens_after_poll(self):
        compiler = shutil.which('clang')
        if not compiler:
            self.skipTest('clang unavailable')
        source = ROOT / 'tests/support/cancel-fifo-reopen.c'
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            binary = folder / 'reopen'
            for flags in ([], ['-DUNI_CANCEL_TEST_PIPE']):
                with self.subTest(flags=flags):
                    subprocess.run([compiler, '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', *flags,
                                    '-I', HEADER.parent, source, '-o', binary], check=True, timeout=60)
                    subprocess.run([binary], cwd=folder, check=True, timeout=10)

    @unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'POSIX wake probe')
    def test_pipe_read_cancellation_and_wake_lifetime(self):
        clang = shutil.which('clang')
        if clang is None:
            self.skipTest('clang unavailable')
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source, binary = folder / 'cancel.c', folder / 'cancel'
            source.write_text(HARNESS, encoding='utf-8')
            variants = [('-O0',), ('-O2',)]
            if sys.platform == 'linux':
                variants.append(('-O2', '-DUNI_CANCEL_TEST_PIPE'))
            for optimization in variants:
                with self.subTest(optimization=optimization):
                    built = subprocess.run([clang, '-std=c11', *optimization, '-pthread', '-Wall', '-Wextra', '-Werror',
                                            '-I', str(HEADER.parent), str(source), '-o', str(binary)],
                                           capture_output=True, text=True, timeout=60)
                    self.assertEqual(built.returncode, 0, built.stderr)
                    run = subprocess.run([str(binary)], capture_output=True, text=True, timeout=60)
                    self.assertEqual(run.returncode, 0, run.stderr)

    @unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'POSIX cancel and identity probes')
    def test_guarded_cancel_pair(self):
        compiler = shutil.which('clang')
        if not compiler:
            self.skipTest('clang unavailable')
        source = ROOT / 'tests/support/cancel-file-pair.c'
        variants = [('-DUNI_THREADS=0',), ('-DUNI_THREADS=1',), ('-DUNI_THREADS=2',),
                    ('-DUNI_THREADS=2', '-DFAIL_WORKER_START'),
                    ('-DUNI_THREADS=2', '-DUNI_MEMORY_LIMIT=65536ULL')]
        if sys.platform == 'linux':
            variants.append(('-DUNI_THREADS=2', '-DUNI_CANCEL_TEST_PIPE'))
        for flags in variants:
            with self.subTest(flags=flags), tempfile.TemporaryDirectory() as temp:
                folder = Path(temp)
                (folder / 'left').write_bytes(b'abc')
                (folder / 'right').write_bytes(b'xyz')
                binary = folder / 'pair'
                command = [compiler, '-std=c11', '-O2', '-pthread', '-Wall', '-Werror', *flags,
                           '-I', str(HEADER.parent), '-I', str(ROOT / 'benchmarks/paired-file-read'),
                           str(source), '-o', str(binary)]
                built = subprocess.run(command, capture_output=True, text=True, timeout=60)
                self.assertEqual(built.returncode, 0, built.stderr)
                result = subprocess.run([binary], cwd=folder, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_unused_cancellation_runtime_is_absent(self):
        for fixture in ('tests/pass/task-parallel.crk', 'tests/fixtures/host-file-stream.crk'):
            with self.subTest(fixture=fixture):
                emitter = CBackend(checked(ROOT / fixture))
                source, _ = emitter.generate()
                for part in (source, emitter.native_header, *emitter.native_modules.values()):
                    self.assertNotIn('probe_pair(', part)
                    self.assertNotIn('uni_cancel_file_read(', part)
                    self.assertNotIn('uni_cancel_file_read_until(', part)
                    self.assertNotIn('uni_cancel_file_input_until(', part)
                    self.assertNotIn('eventfd(', part)
                    self.assertNotIn('UNI_CANCEL_FILE_READ_SUPPORTED', part)
                self.assertNotIn(HEADER.name, emitter.runtime_headers)
