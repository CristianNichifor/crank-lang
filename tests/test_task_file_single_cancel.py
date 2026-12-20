"""Private host cancellation of a direct single-task read on a held FIFO."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend, native_build
from tools.checks.conformance import checked


FIXTURE = Path(__file__).resolve().parent / 'fixtures/task-file-single-cancel.crk'

HOST = r'''
#include <assert.h>
#include <pthread.h>
#include <sched.h>

static int writer;
static uni_cancel_read_wake wake;

static void *interrupt(void *unused) {
    (void)unused;
    while (!__atomic_load_n(&waiting, __ATOMIC_ACQUIRE)) sched_yield();
    assert(uni_cancel_read_signal(&wake) == 0);
    return NULL;
}

int main(int argc, char **argv) {
    assert(argc == 2);
    char mode = argv[1][0];
    assert(uni_cancel_read_open(&wake) == 0);
    writer = open("held", O_RDWR | O_NONBLOCK);
    assert(writer >= 0);
    struct timespec deadline;
    assert(clock_gettime(CLOCK_MONOTONIC, &deadline) == 0);
    deadline.tv_nsec += 50000000;
    if (deadline.tv_nsec >= 1000000000) { deadline.tv_nsec -= 1000000000; ++deadline.tv_sec; }
    uni_task_file_control control = {.wake=&wake, .deadline=mode=='d' ? &deadline : NULL};
    if (mode=='t') {
        deadline.tv_sec += 60;
        expire_on_ready = &deadline;
        control.deadline = &deadline;
    }
    if (mode=='f') control.wake = NULL;
    if (mode!='n') uni_task_file_single_requested = &control;
    pthread_t thread;
    if (mode=='c') assert(pthread_create(&thread, NULL, interrupt, NULL) == 0);
    if (mode=='r') assert(uni_cancel_read_signal(&wake) == 0);
    if (mode=='n' || mode=='a') assert(write(writer, "A", 1) == 1);
    if (mode!='c' && mode!='d') assert(write(writer, "Z", 1) == 1);
    else resume_writer = writer;
    int result = uni_run();
    if (mode=='c') assert(pthread_join(thread, NULL) == 0);
    assert(!uni_task_file_active.control);
    if (mode=='c' || mode=='r') assert(control.results[0] == UNI_CANCEL_READ_CANCELLED);
    if (mode=='d' || mode=='t') assert(control.results[0] == UNI_CANCEL_READ_DEADLINE);
    if (mode=='t') assert(waiting && deadline.tv_sec == 0);
    if (mode=='a') assert(control.results[0] == 1);
    if (mode=='f') assert(control.results[0] == UNI_CANCEL_READ_FAILED);
    uni_task_file_single_requested = NULL;
    uni_cancel_read_close(&wake);
    close(writer);
    return result;
}
'''


class SingleFileCancelTests(unittest.TestCase):
    def generate(self, fixture=FIXTURE, pair=True, cancel=True):
        with patch.object(backend, 'TASK_FILE_PAIR_EXPERIMENT', pair), \
                patch.object(backend, 'TASK_FILE_CANCEL_EXPERIMENT', cancel):
            emitter = backend.CBackend(checked(fixture))
            emitter.generate()
        return emitter

    def test_requires_both_private_switches_and_task_error(self):
        for pair, cancel in ((False, False), (False, True), (True, False)):
            self.assertNotIn('c_task_file_cancel.h', self.generate(pair=pair, cancel=cancel).runtime_headers)
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder) / 'lookalike.crk'
            fixture.write_text(FIXTURE.read_text().replace('include task.Error',
                                                           'Cancelled = "task cancelled", DeadlineExceeded = "expired"'))
            self.assertNotIn('c_task_file_cancel.h', self.generate(fixture).runtime_headers)

    @unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'POSIX cancellable read')
    def test_interrupt_wait_preserve_byte_and_restore_ordinary_read(self):
        emitter = self.generate()
        self.assertNotIn('c_task_file_identity.h', emitter.runtime_headers)
        # Observe entry into the two-descriptor wait. Keep the FIFO empty and
        # its writer open until the host read returns, then feed the next read.
        # In mode t make the byte ready first, then expire the deadline before
        # the syscall. The ordinary read after the caught error must get Z.
        for marker, code in (
                ('#define UNI_CANCEL_FILE_READ_SUPPORTED 1',
                 'UNI_RUNTIME_STORAGE int waiting, resume_writer;\n'
                 'UNI_RUNTIME_STORAGE struct timespec *expire_on_ready;\n'),
                ('int ready = poll(waits, 2,', '__atomic_store_n(&waiting, 1, __ATOMIC_RELEASE);\n'),
                ('if (waits[0].revents & POLLIN)',
                 'if (expire_on_ready && ready > 0) *expire_on_ready = (struct timespec){0,0};\n'),
                ('slot.control->results[slot.index] = count;',
                 'if (resume_writer && write(resume_writer, "Z", 1) != 1) uni_trap();\n')):
            self.assertEqual(emitter.native_header.count(marker), 1)
            emitter.native_header = emitter.native_header.replace(marker, code + marker)
        emitter.native_entry = emitter.native_entry.replace('int main(void)', 'int original(void)') + HOST
        target = native_build.host_target()
        flags = [shutil.which('clang'), '-std=c11', '-O2', '-pthread', *target.thread_options(1)]
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            objects = native_build.build_objects(emitter, folder, flags)
            binary = folder / target.program_name
            subprocess.run([*flags, *objects, '-o', binary, *target.link_options(), *target.math_library()],
                           check=True, timeout=60)
            os.mkfifo(folder / 'held')
            for mode, first in [('c', 'Error.Cancelled\n33'), ('r', 'Error.Cancelled\n33'),
                                ('d', 'Error.DeadlineExceeded\n33'), ('t', 'Error.DeadlineExceeded\n33'),
                                ('f', 'Error.ReadFailed\n33'),
                                ('n', '65'), ('a', '65')]:
                with self.subTest(mode=mode):
                    run = subprocess.run([binary, mode], cwd=folder, capture_output=True, text=True, timeout=10)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertEqual(run.stdout, 'Error.NoReadRight\n' + first + '\n90\n')

    def test_deadline_requires_a_single_forwarded_read(self):
        fixture = FIXTURE.with_name('task-file-deadline.crk')
        self.assertNotIn('c_task_file_cancel.h', self.generate(fixture, cancel=False).runtime_headers)
        with tempfile.TemporaryDirectory() as folder:
            extra = Path(folder) / 'extra.crk'
            extra.write_text(fixture.read_text().replace('return try fs.read', 'print(1)\n    return try fs.read'))
            self.assertNotIn('c_task_file_cancel.h', self.generate(extra).runtime_headers)

    @unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'POSIX cancellable read')
    def test_crank_scope_deadline_interrupts_a_held_fifo(self):
        emitter = self.generate(FIXTURE.with_name('task-file-deadline.crk'))
        # Record the actual timeout passed to the wait on an empty FIFO.
        # The first permitted read uses a test clock, so only the second
        # can get its timeout from a Crank monotonic deadline.
        for marker, code in (
                ('#define UNI_CANCEL_FILE_READ_SUPPORTED 1',
                 'UNI_RUNTIME_STORAGE int timed_wait;\n'),
                ('int ready = poll(waits, 2,',
                 'if (timeout > 0) timed_wait = timeout;\n')):
            self.assertEqual(emitter.native_header.count(marker), 1)
            emitter.native_header = emitter.native_header.replace(marker, code + marker)
        emitter.native_entry = emitter.native_entry.replace('int main(void)', 'int original(void)') + r'''
#include <assert.h>
int main(int argc, char **argv) {
    assert(argc == 2);
    char mode = argv[1][0];
    int writer = open("held", O_RDWR | O_NONBLOCK);
    assert(writer >= 0);
    assert(write(writer, "A", 1) == 1);
    uni_cancel_read_wake wake;
    assert(uni_cancel_read_open(&wake) == 0);
    struct timespec later;
    assert(clock_gettime(CLOCK_MONOTONIC, &later) == 0);
    later.tv_sec += 60;
    struct timespec expired = {0, 0};
    uni_task_file_control control = {.wake=&wake};
    if (mode=='l') control.deadline = &later;
    if (mode=='e') control.deadline = &expired;
    const struct timespec *borrowed = control.deadline;
    if (mode=='n') assert(write(writer, "B", 1) == 1);
    else uni_task_file_single_requested = &control;
    int result = uni_run();
    assert(!uni_task_file_active.control && control.deadline == borrowed);
    if (mode!='n') assert(control.results[0] == UNI_CANCEL_READ_DEADLINE);
    if (mode=='l' || mode=='s') assert(timed_wait > 0 && timed_wait <= 100);
    else assert(timed_wait == 0);
    uni_task_file_single_requested = NULL;
    uni_cancel_read_close(&wake);
    close(writer);
    return result;
}
'''
        target = native_build.host_target()
        flags = [shutil.which('clang'), '-std=c11', '-O2', *target.thread_options(1)]
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            objects = native_build.build_objects(emitter, folder, flags)
            binary = folder / target.program_name
            subprocess.run([*flags, *objects, '-o', binary, *target.link_options(), *target.math_library()],
                           check=True, timeout=60)
            os.mkfifo(folder / 'held')
            stopped = 'Error.DeadlineExceeded\n'
            for mode, rest in [('s', '65\n' + stopped + '65\n'), ('l', '65\n' + stopped + '65\n'),
                               ('e', (stopped + '33\n') * 2), ('n', '65\n66\n')]:
                with self.subTest(mode=mode):
                    run = subprocess.run([binary, mode], cwd=folder, capture_output=True, text=True, timeout=10)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertEqual(run.stdout, stopped + '33\n' + rest)
