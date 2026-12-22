"""Exercise the hosted scheduler with the real C task and trap ABI."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


RUNTIME = Path(__file__).resolve().parents[1] / "runtime/c"
HARNESS = r"""
#define _GNU_SOURCE 1
#ifdef __APPLE__
#define _XOPEN_SOURCE 700
#define _DARWIN_C_SOURCE 1
#endif
#define UNI_THREADS 2
#include <assert.h>
#include "c_runtime.h"
#ifndef _WIN32
/* Reject the third stack to exercise all-or-caller dispatch. */
#include <sys/mman.h>
static int refusal;
static void *reserve(void *addr, size_t size, int prot, int flags, int fd, off_t off) {
    if (refusal && !--refusal) return MAP_FAILED;
    return mmap(addr, size, prot, flags, fd, off);
}
#define mmap reserve
#endif
#include "c_task_io_fibers.h"
static int visits, round_no, serial;

static int ready(int mask, int timeout) {
    assert(!uni_task_io_active() && !uni_running);
    assert(mask == 3 && timeout == 2 && visits == 32);
    ++round_no;
    return round_no == 3 ? -1 : 0;
}
static void nested(uni_task *task, int depth) {
    volatile unsigned value = task->index + depth;
    if (depth) nested(task, depth - 1);
    else for (int i = 0; i < 3; ++i) {
        assert(round_no == i);
        errno = 100 + task->index;
        int result = uni_task_io_park(task->index ? 1 : 2, task->index ? 9 : 2);
        assert(errno == 100 + (int)task->index);
        assert(result == (i == 2 ? -1 : 1));
        assert(uni_running == task && uni_task_io_active());
    }
    assert(value == task->index + depth);
}
static void execute(uni_task *task) {
    if (serial) {
        assert(!uni_task_io_active() && !uni_task_io_park(1, 2));
        ++visits;
        return;
    }
    assert(task->index == (unsigned)visits++);
    if (task->index == 31) {
        uni_task_io_trap_turn();
        uni_trap_turn();
        assert(round_no == 3 && task->batch[30]->ended);
    } else nested(task, 5);
}
static void run(int enabled) {
    uni_task frames[32] = {0};
    uni_task *tasks[32];
    visits = round_no = 0;
    for (unsigned i = 0; i < 32; ++i) {
        tasks[i] = &frames[i];
        frames[i].run = execute;
    }
    uni_task_io_fibers(tasks, 32, enabled, ready);
    assert(visits == 32 && !uni_task_io_active() && !uni_running);
    assert(round_no == (serial ? 0 : 3));
    if (!serial) for (unsigned i = 0; i < 32; ++i)
        assert(frames[i].ended && frames[i].state == 2);
}
/* Both the first finite operation and the coordinator wait must be live.
   Neither a sequential caller nor a coordinator running the file can pass. */
static int worker_entered, coordinator_entered, fallback, finite_count;
static int rendezvous(int mask, int timeout) {
    assert(mask == 1 && timeout == 5 && !uni_task_io_active() && !uni_running);
    __atomic_store_n(&coordinator_entered, 1, __ATOMIC_RELEASE);
    while (!__atomic_load_n(&worker_entered, __ATOMIC_ACQUIRE)) UNI_POOL_YIELD();
    return 1;
}
static void mixed(uni_task *task) {
    assert(uni_running == task && !task->outer && task->batch[task->index] == task);
    if (task->index == 1) {
        assert(uni_task_io_active() && uni_task_io_park(1, 5) == 1);
        assert(__atomic_load_n(&worker_entered, __ATOMIC_ACQUIRE));
        uni_task_io_trap_turn();
        uni_trap_turn();
    } else {
        assert(uni_task_io_active() == fallback);
        if (!task->index) {
            __atomic_store_n(&worker_entered, 1, __ATOMIC_RELEASE);
            if (!fallback)
                while (!__atomic_load_n(&coordinator_entered, __ATOMIC_ACQUIRE)) UNI_POOL_YIELD();
        }
        ++finite_count;
    }
}
static void run_mixed(void) {
    uni_task frames[3] = {0};
    uni_task *tasks[3];
    for (unsigned i = 0; i < 3; ++i) {
        tasks[i] = &frames[i];
        frames[i].run = mixed;
    }
    worker_entered = coordinator_entered = finite_count = 0;
    uni_task_io_mixed(tasks, 3, 1, rendezvous, 2);
    assert(finite_count == 2 && coordinator_entered && !uni_running);
    for (unsigned i = 0; i < 3; ++i) assert(frames[i].ended && frames[i].state == 2);
}
int main(void) {
    serial = 1;
    run(0);
#ifndef _WIN32
    refusal = 3;
    run(1);
    assert(!refusal);
#endif
    serial = 0;
    run(1);
    run(1);
    fallback = 1;
    uni_pool.started = -1;
    run_mixed();
    uni_pool.started = 0;
    fallback = 0;
    for (int i = 0; i < 132; ++i) run_mixed();
    return 0;
}
"""


def runtime():
    # Match the emitter's extraction of the normal pool startup code.
    header = (RUNTIME / "c_runtime.h").read_text()
    start = header.index("    if (!uni_pool.started) {")
    end = header.index("    if (uni_pool.started < 0", start)
    function = "static void uni_pool_start_locked(void) {\n" + header[start:end] + "}\n"
    header = header[:start] + "    uni_pool_start_locked();\n" + header[end:]
    marker = "static void uni_task_group_ordered("
    return header.replace(marker, function + marker)


class IoFiberTests(unittest.TestCase):
    def test_stackful_rounds_and_refusal(self):
        with tempfile.TemporaryDirectory() as work:
            source = Path(work) / "fibers.c"
            exe = Path(work) / "fibers.exe"
            source.with_name("c_runtime.h").write_text(runtime())
            source.write_text(HARNESS)
            flags = [] if sys.platform == "win32" else ["-pthread"]
            subprocess.run(["clang", "-O2", "-std=c11", *flags, "-I", RUNTIME, source,
                            "-o", exe], check=True, timeout=60)
            subprocess.run([exe], check=True, timeout=15)
