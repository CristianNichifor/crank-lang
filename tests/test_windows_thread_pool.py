"""The Windows branch of the native task pool in c_runtime.h, without Windows.

No Windows runs here. Clang checks that the branch compiles for
x86_64-pc-windows-msvc and imports the Win32 calls it declares by hand; then
GCC or Clang runs the same branch on Linux against stand-ins for those calls
built on pthreads, so the pool logic is exercised through its Windows macros.
"""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

RUNTIME = Path(__file__).parents[1] / "runtime/c/c_runtime.h"
START = "#if UNI_THREADS\n/* Strategy B"
END = "#endif\n/* Keeps the constant code"
WIN32_CALLS = ("AcquireSRWLockExclusive", "ReleaseSRWLockExclusive", "SleepConditionVariableSRW", "WakeConditionVariable",
               "WakeAllConditionVariable", "CreateThread", "CloseHandle", "SwitchToThread", "GetModuleHandleExA")

PRELUDE = r"""
#include <stddef.h>
#include <stdint.h>
typedef uint8_t uni_u8;
#ifndef UNI_RUNTIME_STORAGE
#define UNI_RUNTIME_STORAGE static __attribute__((unused))
#endif
#ifndef UNI_RUNTIME_INIT
#define UNI_RUNTIME_INIT(...) __VA_ARGS__
#endif
"""

# Before the block: the Windows spellings it uses, as on a GNU compiler.
STANDIN_HEAD = r"""
#include <pthread.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#define __declspec(x)
#define __stdcall
"""

# After the block: the Win32 calls on pthreads, checking how the pool calls them.
STANDIN_API = r"""
static pthread_mutex_t standin_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t standin_work = PTHREAD_COND_INITIALIZER, standin_done = PTHREAD_COND_INITIALIZER;
static int standin_bad, standin_threads, standin_closed, pins;
int GetModuleHandleExA(unsigned long flags, const char *address, struct HINSTANCE__ **module) {
    if (flags != 5 || address != (const char *)&uni_pool || !module || ++pins != 1) standin_bad = 1;
#ifdef REFUSE_PIN
    return 0;
#else
    return 1;
#endif
}
static pthread_t standin_main;
static pthread_cond_t *standin_cond(uni_pool_cond_t *cond) {
    if (cond == &uni_pool.work) return &standin_work;
    if (cond == &uni_pool.done) return &standin_done;
    standin_bad = 1; return &standin_done;
}
void AcquireSRWLockExclusive(uni_pool_lock_t *lock) { if (lock != &uni_pool.lock) standin_bad = 1; pthread_mutex_lock(&standin_lock); }
void ReleaseSRWLockExclusive(uni_pool_lock_t *lock) { if (lock != &uni_pool.lock) standin_bad = 1; pthread_mutex_unlock(&standin_lock); }
int SleepConditionVariableSRW(uni_pool_cond_t *cond, uni_pool_lock_t *lock, unsigned long milliseconds, unsigned long flags) {
    if (lock != &uni_pool.lock || milliseconds != 0xffffffffUL || flags) standin_bad = 1;
    return !pthread_cond_wait(standin_cond(cond), &standin_lock);
}
void WakeConditionVariable(uni_pool_cond_t *cond) { pthread_cond_signal(standin_cond(cond)); }
void WakeAllConditionVariable(uni_pool_cond_t *cond) { pthread_cond_broadcast(standin_cond(cond)); }
typedef struct { unsigned long (*start)(void *); void *argument; } standin_start;
static void *standin_trampoline(void *start) {
    standin_start begin = *(standin_start *)start;
    free(start);
    begin.start(begin.argument);
    return 0;
}
void *CreateThread(void *attributes, size_t stack, unsigned long (*start)(void *), void *argument, unsigned long flags, unsigned long *id) {
    if (pins != 1 || attributes || id || stack != (size_t)8 << 20 || flags != 0x10000UL || !pthread_equal(pthread_self(), standin_main)) standin_bad = 1;
#ifdef REFUSE_WORKERS
    attempts++;
    return 0;
#endif
    standin_start *begin = malloc(sizeof *begin);
    pthread_t thread;
    begin->start = start; begin->argument = argument;
    if (pthread_create(&thread, 0, standin_trampoline, begin)) { free(begin); return 0; }
    pthread_detach(thread);
    standin_threads++;
    return &standin_threads;
}
int CloseHandle(void *handle) { if (handle != &standin_threads) standin_bad = 1; standin_closed++; return 1; }
int SwitchToThread(void) { return !sched_yield(); }

"""

STANDIN_TAIL = STANDIN_API + r"""
typedef struct { uni_task task; unsigned long long from, to, sum; int nested; } work;
static void sum_range(uni_task *task) {
    work *w = (work *)task;
    if (w->nested) {
        /* A task that runs a batch of its own, as a nested scope does. */
        work inner[3]; uni_task *batch[3];
        unsigned long long step = (w->to - w->from) / 3;
        for (int i = 0; i < 3; i++) {
            inner[i] = (work){{sum_range, 0}, w->from + step * i, i == 2 ? w->to : w->from + step * (i + 1), 0, 0};
            batch[i] = &inner[i].task;
        }
        uni_task_group(batch, 3, 1);
        w->sum = inner[0].sum + inner[1].sum + inner[2].sum;
        return;
    }
    unsigned long long sum = 0;
    for (unsigned long long i = w->from; i < w->to; i++) sum += i * i % 7;
    w->sum = sum;
}
int main(void) {
    standin_main = pthread_self();
    for (unsigned round = 0; round < 200; round++) {
        unsigned n = 1 + round % 40;
        work tasks[40]; uni_task *batch[40];
        for (unsigned i = 0; i < n; i++) {
            tasks[i] = (work){{sum_range, 0}, i * 3000ULL, (i + 1) * 3000ULL, 0, (int)((round + i) % 5 == 0)};
            batch[i] = &tasks[i].task;
        }
        uni_task_group(batch, n, 1);
        AcquireSRWLockExclusive(&uni_pool.lock);
        if (uni_pool.count || uni_running) return 2;
        for (unsigned i = 0; i < UNI_TASK_QUEUE; i++)
            if (uni_pool.queue[i]) return 3;
        ReleaseSRWLockExclusive(&uni_pool.lock);
        for (unsigned i = 0; i < n; i++) {
            unsigned long long expected = 0;
            for (unsigned long long k = i * 3000ULL; k < (i + 1) * 3000ULL; k++) expected += k * k % 7;
            if (tasks[i].sum != expected || tasks[i].task.state == 1) { printf("round %u task %u\n", round, i); return 1; }
        }
    }
    printf("threads %d closed %d bad %d\n", standin_threads, standin_closed, standin_bad);
    return 0;
}
"""


def pool_block():
    text = RUNTIME.read_text()
    start = text.index(START)
    return text[start:text.index(END, start) + len("#endif\n")]


def windows_clang():
    """Clang, when it compiles for x86_64-pc-windows-msvc (no Windows headers needed here)."""
    clang = shutil.which("clang")
    if not clang: return None
    probe = subprocess.run([clang, "--target=x86_64-pc-windows-msvc", "-x", "c", "-fsyntax-only", "-"],
                           input="int x;\n", capture_output=True, text=True)
    return clang if probe.returncode == 0 else None


class WindowsPoolTests(unittest.TestCase):
    def test_the_pool_has_one_windows_branch_beside_pthreads(self):
        block = pool_block()
        self.assertEqual(block.count("#ifdef _WIN32\n"), 2)
        self.assertNotIn("#include <windows.h>", block)
        for call in WIN32_CALLS:
            self.assertRegex(block, rf"__declspec\(dllimport\) [a-z ]+\*?__stdcall {call}\(", call)
        # Outside the two platform branches the pool names neither pthreads nor Win32.
        shared = block.split("#endif\ntypedef struct uni_task {", 1)[1]
        for name in ("pthread_mutex", "pthread_cond", "sched_yield", *WIN32_CALLS[:5], "SwitchToThread"):
            self.assertNotIn(name, shared)

    @unittest.skipIf(windows_clang() is None, "needs clang with the x86_64-pc-windows-msvc target")
    def test_the_windows_branch_compiles_for_msvc_and_imports_win32(self):
        with tempfile.TemporaryDirectory() as folder:
            source, objects = Path(folder) / "pool.c", Path(folder) / "pool.o"
            source.write_text(PRELUDE + "#define UNI_THREADS 4\n" + pool_block() +
                              "void run(uni_task **tasks, unsigned n) { uni_task_group(tasks, n, 1); uni_trap_turn(); }\n")
            subprocess.run([windows_clang(), "--target=x86_64-pc-windows-msvc", "-std=c11", "-O2", "-Wall", "-Werror",
                            "-c", str(source), "-o", str(objects)], check=True)
            nm = shutil.which("llvm-nm")
            if nm is None: self.skipTest("needs llvm-nm to list the imports")
            symbols = subprocess.run([nm, "-u", str(objects)], capture_output=True, text=True, check=True).stdout
            for call in WIN32_CALLS: self.assertIn(f"__imp_{call}", symbols)
            self.assertNotIn("pthread", symbols)

    @unittest.skipIf(windows_clang() is None or shutil.which("lld-link") is None,
                     "needs clang with the x86_64-pc-windows-msvc target and lld-link")
    def test_split_objects_share_the_pool_and_thread_local_state(self):
        # Link two COFF objects with the same storage rules as native_build.py.
        # Taking the addresses needs no Windows SDK or runtime library.
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            storage = '#define UNI_RUNTIME_STORAGE __attribute__((visibility("hidden")))\n'
            block = PRELUDE + "#define UNI_THREADS 4\n" + pool_block()
            units = {
                "runtime": storage + block + "unsigned long _tls_index;\n"
                           "void *runtime_pool(void) { return &uni_pool; }\n"
                           "void *runtime_task(void) { return &uni_running; }\n",
                "module": storage.replace("__attribute__", "extern __attribute__")
                          + "#define UNI_RUNTIME_INIT(...)\n" + block
                          + "void *module_pool(void) { return &uni_pool; }\n"
                            "void *module_task(void) { return &uni_running; }\n",
            }
            objects = []
            for name, text in units.items():
                source, obj = folder / f"{name}.c", folder / f"{name}.o"
                source.write_text(text)
                subprocess.run([windows_clang(), "--target=x86_64-pc-windows-msvc", "-std=c11", "-O2", "-Wall", "-Werror",
                                "-Wno-unused-function", "-c", str(source), "-o", str(obj)], check=True)
                objects.append(obj)
            subprocess.run(["lld-link", "/dll", "/noentry", "/nodefaultlib", f"/out:{folder / 'pool.dll'}",
                            "/export:runtime_pool", "/export:runtime_task", "/export:module_pool", "/export:module_task",
                            *map(str, objects)], check=True)

    @unittest.skipIf(shutil.which("cc") is None, "needs a C compiler")
    def test_refused_workers_leave_no_queue_and_run_in_source_order(self):
        posix = r"""
static int attempts, destroyed;
#define pthread_create(...) (++attempts, 1)
#define pthread_attr_destroy(p) (++destroyed, pthread_attr_destroy(p))
#if FAIL_INIT
#define pthread_attr_init(p) 1
#endif
#if FAIL_GUARD
#define pthread_attr_setguardsize(p, n) 1
#elif defined(_WIN32)
/* MinGW winpthreads may not support guard sizes. Exercise the successful
   setup path as well as the injected failure, without starting a worker. */
#define pthread_attr_setguardsize(p, n) (assert((p) && (n) == UNI_WORKER_GUARD), 0)
#endif
/* The compiler may predefine _WIN32. Select the pthread branch only after
   the host headers have been read with their original platform macros. */
#undef _WIN32
"""
        main = r"""
static unsigned next;
static void check(uni_task *task) {
    assert(task == uni_running && task->index == next);
    next++;
}
int main(void) {
#ifdef _WIN32
    standin_main = pthread_self();
#endif
    for (unsigned round = 0; round < UNI_TASK_QUEUE; round++) {
        uni_task tasks[4] = {{check}, {check}, {check}, {check}};
        uni_task *batch[] = {tasks, tasks+1, tasks+2, tasks+3};
        next = 0;
        uni_task_group(batch, 4, 1);
        assert(next == 4 && !uni_pool.count && !uni_running);
        for (int i = 0; i < 4; i++) assert(tasks[i].ended);
    }
#ifdef _WIN32
    assert(pins == 1 && !standin_bad);
#ifdef REFUSE_PIN
    assert(attempts == 0);
#else
    assert(attempts == 3);
#endif
#else
    assert(attempts == (FAIL_INIT || FAIL_GUARD ? 3 : 6));
    assert(destroyed == !FAIL_INIT);
#endif
}
"""
        for mode in ("windows", "pin", "posix", "init", "guard"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                source, binary = Path(folder) / "pool.c", Path(folder) / "pool"
                win = mode in ("windows", "pin")
                defines = ("#define _WIN32 1\nstatic int attempts;\n#define REFUSE_WORKERS 1\n" if win else
                           f"#define FAIL_INIT {int(mode == 'init')}\n#define FAIL_GUARD {int(mode == 'guard')}\n" + posix)
                if mode == "pin": defines += "#define REFUSE_PIN 1\n"
                source.write_text(STANDIN_HEAD + PRELUDE + "#include <assert.h>\n#define UNI_THREADS 4\n" + defines
                                  + pool_block() + (STANDIN_API if win else "") + main)
                subprocess.run(["cc", "-std=gnu11", "-O1", "-w", "-pthread", str(source), "-o", str(binary)], check=True)
                subprocess.run([str(binary)], check=True, timeout=10)

    @unittest.skipIf(shutil.which("cc") is None, "needs a C compiler")
    def test_the_windows_branch_runs_every_batch_on_stand_in_calls(self):
        with tempfile.TemporaryDirectory() as folder:
            source, binary = Path(folder) / "pool.c", Path(folder) / "pool"
            source.write_text(STANDIN_HEAD + PRELUDE + "#define _WIN32 1\n#define UNI_THREADS 4\n" + pool_block() + STANDIN_TAIL)
            subprocess.run(["cc", "-std=gnu11", "-O1", "-w", "-pthread", str(source), "-o", str(binary)], check=True)
            result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=60)
            self.assertEqual((result.returncode, result.stdout), (0, "threads 3 closed 3 bad 0\n"))


if __name__ == "__main__":
    unittest.main()
