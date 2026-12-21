"""Run the Windows host team with the SDK on Windows and a pthread model on Linux."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend, module_header
from crank_lang.backends.c.native_build import host_target
from tools.checks.conformance import checked


ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / 'tools/checks/native_team'

# Only the host adapter sees these headers. The Crank library uses the normal
# Linux runtime. Require a completed wait before each simulated handle close.
MODEL = r'''
#pragma once
#include <pthread.h>
#include <sched.h>
#include <stdlib.h>
#define _WIN32 1
#define __stdcall
#define STACK_SIZE_PARAM_IS_A_RESERVATION 0x10000u
#define INFINITE 0xffffffffu
#define WAIT_OBJECT_0 0
typedef pthread_mutex_t SRWLOCK;
typedef pthread_cond_t CONDITION_VARIABLE;
typedef unsigned long DWORD;
typedef struct thread {
    pthread_t id;
    unsigned (*entry)(void *);
    void *arg;
    int joined;
} *HANDLE;
#define InitializeSRWLock(lock) assert(!pthread_mutex_init(lock, NULL))
#define InitializeConditionVariable(cv) assert(!pthread_cond_init(cv, NULL))
#define AcquireSRWLockExclusive(lock) assert(!pthread_mutex_lock(lock))
#define ReleaseSRWLockExclusive(lock) assert(!pthread_mutex_unlock(lock))
#define WakeAllConditionVariable(cv) assert(!pthread_cond_broadcast(cv))
#define WakeConditionVariable(cv) assert(!pthread_cond_signal(cv))
#define GetCurrentThreadId() pthread_self()
#define Sleep(ms) sched_yield()
static int SleepConditionVariableSRW(CONDITION_VARIABLE *cv, SRWLOCK *lock, DWORD ms, DWORD flags) {
    assert(ms == INFINITE && !flags);
    return !pthread_cond_wait(cv, lock);
}
static void *launch(void *arg) {
    HANDLE t = arg;
    assert(!t->entry(t->arg));
    return NULL;
}
static uintptr_t _beginthreadex(void *security, unsigned stack, unsigned (*entry)(void *),
                                void *arg, unsigned flags, unsigned *id) {
    assert(!security && !id && stack == (8u << 20) && flags == STACK_SIZE_PARAM_IS_A_RESERVATION);
    HANDLE t = calloc(1, sizeof *t);
    assert(t);
    t->entry = entry;
    t->arg = arg;
    assert(!pthread_create(&t->id, NULL, launch, t));
    return (uintptr_t)t;
}
static DWORD WaitForSingleObject(HANDLE t, DWORD ms) {
    assert(!t->joined && ms == INFINITE && !pthread_join(t->id, NULL));
    t->joined = 1;
    return WAIT_OBJECT_0;
}
static int CloseHandle(HANDLE t) {
    assert(t->joined);
    free(t);
    return 1;
}
'''


class WindowsNativeTeam(unittest.TestCase):
    def test_scoped_jobs_drain_cancel_and_retire_partial_startup(self):
        require_arm64 = os.environ.get('CRANK_REQUIRE_WINDOWS_ARM64') == '1'
        if require_arm64:
            self.assertEqual(sys.platform, 'win32')
        elif sys.platform not in ('win32', 'linux') or not shutil.which('clang'):
            self.skipTest('Windows or Linux Clang')
        target = host_target()
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            entry = folder / 'lib.crk'
            entry.write_text((PROBE / 'job.crk').read_text())
            emitter = CBackend(checked(entry))
            (folder / 'module.c').write_text(emitter.generate()[0])
            (folder / 'module.h').write_text(module_header(emitter))
            if sys.platform == 'linux':
                (folder / 'windows.h').write_text(MODEL)
                (folder / 'process.h').write_text('')
            obj = folder / 'module.o'
            binary = folder / target.program_name
            cc = ['clang', '-std=c11', '-O2']
            if require_arm64:
                cc.extend(['--target=aarch64-pc-windows-msvc', '-DCRANK_REQUIRE_WINDOWS_ARM64'])
            subprocess.run([*cc, '-c', folder / 'module.c', '-o', obj], check=True, timeout=60)
            subprocess.run([*cc, '-Wall', '-Wextra', '-Werror', '-I', folder, '-I', ROOT / 'runtime/c',
                            PROBE / 'check_windows.c', obj, *target.link_options(), *target.math_library(),
                            *([] if sys.platform == 'win32' else ['-pthread']), '-o', binary],
                           check=True, timeout=60)
            done = subprocess.run([binary], check=True, capture_output=True, text=True, timeout=30)
            self.assertEqual((done.stdout, done.stderr), ('joined\n', ''))
