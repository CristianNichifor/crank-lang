"""Exercise the native pool below the compiler eligibility check, including wraparound."""
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend
from crank_lang.backends.c.native_build import host_target
from tools.checks.conformance import checked


FIXTURE = Path(__file__).parent / 'fixtures/task-file-read-group.crk'

STARTUP = r'''
#include <assert.h>
#include <errno.h>
static int refuse;
static int start_worker(pthread_t *thread, const pthread_attr_t *attr, void *(*run)(void *), void *arg) {
    return refuse ? EAGAIN : pthread_create(thread,attr,run,arg);
}
#define pthread_create start_worker
'''

GUARD = r'''
static uni_cancel_read_wake wake;
static unsigned lookups;
static int stop_on_last;
static int lookup(int fd, struct stat *info) {
    int result = fstat(fd, info);
    if (++lookups == 32 && stop_on_last) assert(!uni_cancel_read_signal(&wake));
    return result;
}
'''

HOST = r'''
typedef struct {
    uni_task task;
    uni_task_file_slot slot;
    unsigned index, visits;
    int fd;
} operation;
static pthread_t owner;
static unsigned ordered, finished;
static int serial;
enum mode { POOL, ALIAS, CANCEL, REFUSE, MIXED, MIXED_REFUSE, OVERSUBSCRIBED };

static void execute(uni_task *task) {
    operation *op = (operation *)task;
    assert(__atomic_fetch_add(&op->visits, 1, __ATOMIC_RELAXED) == 0);
    if (serial) {
        assert(pthread_equal(owner, pthread_self()));
        assert(op->index == ordered++);
    } else if (!op->index) {
        /* Let the single worker drain the whole queue before reclaim.
           Repeated submissions wrap the head past UNI_TASK_QUEUE. */
        while (__atomic_load_n(&finished, __ATOMIC_ACQUIRE) != 31) UNI_POOL_YIELD();
    } else {
        assert(!pthread_equal(owner, pthread_self()));
    }
    unsigned char byte = 0;
    if (stop_on_last) {
        assert(!uni_task_file_active.control);
        uni_task_file_active = op->slot;
        assert(uni_task_file_input(op->fd, &byte, 1, NULL) == UNI_CANCEL_READ_CANCELLED);
        uni_task_file_active = (uni_task_file_slot){0};
    } else if (op->index % 2) {
        byte = (unsigned char)(op->index + 1);
        assert(write(op->fd, &byte, 1) == 1);
    } else {
        assert(read(op->fd, &byte, 1) == 1 && byte == op->index);
    }
    __atomic_fetch_add(&finished, 1, __ATOMIC_RELEASE);
}

static void batch(int *files, unsigned count, enum mode mode) {
    operation ops[32] = {0};
    uni_task *tasks[32];
    uni_task_file_slot *slots[32];
    for (unsigned i = 0; i < count; ++i) {
        ops[i].task.run = execute;
        ops[i].fd = files[i];
        ops[i].index = i;
        slots[i] = &ops[i].slot;
        tasks[i] = &ops[i].task;
        assert(lseek(files[i], 0, SEEK_SET) == 0);
    }
    serial = mode != POOL && mode != MIXED;
    stop_on_last = mode == CANCEL;
    ordered = finished = lookups = 0;
    uni_task_file_control control = {.wake=&wake};
    uni_task_file_requested = stop_on_last ? &control : NULL;
    uni_u8 executor = uni_task_file_prepare(slots, count, 1, 0, 0, 0);
    assert(executor);
    if (mode == MIXED || mode == MIXED_REFUSE) {
        /* Include the highest task bit and the last worker dispatch slot. */
        assert(count == 32);
        uni_task_mixed_group(tasks, files + 1, count - 2, count, 0x80000001u, executor);
    } else if (mode == OVERSUBSCRIBED) {
        /* Three blocking sites cannot be admitted on the two-thread pool. */
        uni_task_mixed_group(tasks, files + 3, count - 3, count, 7u, executor);
    } else {
        uni_task_file_group(tasks, files, count, executor);
    }
    uni_task_file_requested = NULL;
    assert(finished == count && ordered == (serial ? count : 0));
    unsigned expected_lookups = count;
    if (mode == MIXED || mode == MIXED_REFUSE) expected_lookups -= 2;
    if (mode == OVERSUBSCRIBED) expected_lookups = 0;
    assert(lookups == expected_lookups);
    for (unsigned i = 0; i < count; ++i) {
        assert(ops[i].visits == 1);
        if (stop_on_last) assert(control.results[i] == UNI_CANCEL_READ_CANCELLED);
        off_t expected = stop_on_last ? 0 : 1;
        if (mode == ALIAS && (i == 0 || i == 31)) expected = 2;
        if (!stop_on_last && i % 2) {
            unsigned char byte;
            assert(pread(files[i], &byte, 1, expected - 1) == 1 && byte == i + 1);
        }
        assert(lseek(files[i], 0, SEEK_CUR) == expected);
    }
}

int main(int argc, char **argv) {
    assert(argc == 2);
    owner = pthread_self();
    refuse = argv[1][0] == 'r';
    int files[32];
    for (unsigned i = 0; i < 32; ++i) {
        char path[] = "sched-XXXXXX";
        files[i] = mkstemp(path);
        assert(files[i] >= 0 && !unlink(path));
        unsigned char byte = (unsigned char)i;
        assert(write(files[i], &byte, 1) == 1);
    }
    assert(!uni_task_files_distinct(files, 33));
    if (refuse) {
        for (unsigned n = 2; n <= 32; ++n) batch(files, n, REFUSE);
        batch(files, 32, MIXED_REFUSE);
        assert(uni_pool.started < 0);
    } else {
        for (unsigned round = 0; round < 12; ++round) batch(files, 32, POOL);
        assert(uni_pool.started == 1);
        batch(files, 32, MIXED);
        batch(files, 32, OVERSUBSCRIBED);
        int last = files[31];
        files[31] = dup(files[0]);
        assert(files[31] >= 0);
        batch(files, 32, ALIAS);
        assert(!close(files[31]));
        files[31] = last;
        assert(!uni_cancel_read_open(&wake));
        batch(files, 32, CANCEL);
        uni_cancel_read_close(&wake);
        batch(files, 32, POOL);
    }
    for (unsigned i = 0; i < 32; ++i) assert(!close(files[i]));
    return 0;
}
'''


@unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'POSIX file identity checks')
class NativeFileScheduler(unittest.TestCase):
    def test_mixed_groups_cross_queue_boundary_without_replay(self):
        with patch.object(backend, 'TASK_FILE_PAIR_EXPERIMENT', True), \
                patch.object(backend, 'TASK_FILE_CANCEL_EXPERIMENT', True):
            source, _ = backend.CBackend(checked(FIXTURE.resolve())).generate()
        # Isolate the runtime's dispatch contract from the smaller legacy read bound.
        source, n = re.subn(r'(?m)^#define UNI_TASK_FILE_LIMIT \d+$',
                            '#define UNI_TASK_FILE_LIMIT 32', source, count=1)
        self.assertEqual(n, 1)
        for marker, injection in [('static UNI_POOL_WORKER_RESULT uni_pool_worker(', STARTUP),
                                  ('static inline int uni_task_files_distinct(', GUARD)]:
            self.assertEqual(source.count(marker), 1)
            source = source.replace(marker, injection + marker)
        source = source.replace('fstat(files[i],&info)', 'lookup(files[i],&info)')
        source = source.replace('int main(void)', 'int original(void)') + HOST
        target = host_target()
        with tempfile.TemporaryDirectory() as work:
            c = Path(work) / 'sched.c'
            c.write_text(source)
            binary = Path(work) / target.program_name
            subprocess.run(['clang', '-std=c11', '-O2', *target.thread_options(2), c,
                            '-o', binary, *target.link_options(), *target.math_library()],
                           check=True, timeout=90)
            for mode in ('pool', 'refuse'):
                with self.subTest(mode=mode):
                    subprocess.run([binary, mode], cwd=work, check=True, timeout=30)
