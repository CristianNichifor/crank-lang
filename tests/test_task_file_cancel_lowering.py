"""Private host cancellation on generated read-pair frames, including split C units."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend, native_build
from tools.checks.conformance import checked


FIXTURES = Path(__file__).resolve().parents[1] / 'tests/fixtures'
BRANCHES = FIXTURES / 'task-file-read-branches.crk'
OFFSETS = FIXTURES / 'task-file-read-offsets.crk'
RIGHTS = FIXTURES / 'task-file-read-errors.crk'

HOST = r'''
#include <assert.h>
int main(int argc, char **argv) {
    assert(argc==2);
    char mode=argv[1][0];
    trace_race=mode=='w' || mode=='p';
    trace_worker_first=mode=='p';
    trace_between=mode=='b';
    trace_guard=mode;
    uni_cancel_read_wake wake;
    assert(uni_cancel_read_open(&wake)==0);
    struct timespec deadline={0,0};
    int timed=mode=='e' || mode=='t' || mode=='h' || mode=='j';
    if (timed) {
        assert(clock_gettime(CLOCK_MONOTONIC,&deadline)==0);
        deadline.tv_sec+=60;
    }
    trace_deadline=&deadline;
    trace_wake=&wake;
    uni_task_file_control control={.wake=&wake, .deadline=(mode=='d' || timed) ? &deadline : NULL};
    if (mode=='c' || mode=='r') assert(uni_cancel_read_signal(&wake)==0);
    if (mode!='n') uni_task_file_requested=&control;
    int result=uni_run();
    assert(!uni_task_file_active.control);
    uni_task_file_requested=NULL;
    if (mode=='c' || mode=='d' || mode=='r' || mode=='e' || mode=='s') {
        int stopped=(mode=='d' || mode=='e') ? UNI_CANCEL_READ_DEADLINE : UNI_CANCEL_READ_CANCELLED;
        assert(trace_guards==((mode=='s' || mode=='e') ? 1 : 0));
        assert(!uni_pool.started);
        assert(control.results[0]==(mode=='r' ? INT_MIN : stopped));
        assert(control.results[1]==stopped);
    }
    if (mode=='i' || mode=='j') {
        assert(trace_guards==1 && trace_queries==1 && trace_sent && !uni_pool.started);
        /* The second pair sees the sticky wake before either lookup. */
        assert(control.results[0]==UNI_CANCEL_READ_CANCELLED && control.results[1]==UNI_CANCEL_READ_CANCELLED);
    }
    if (mode=='l' || mode=='t') {
        int stopped=mode=='l' ? UNI_CANCEL_READ_CANCELLED : UNI_CANCEL_READ_DEADLINE;
        assert(trace_guards==2);
        assert(control.results[0]==stopped && control.results[1]==stopped);
    }
    if (mode=='h') {
        assert(trace_guards==3 && trace_sent);
        assert(control.results[0]==UNI_CANCEL_READ_DEADLINE);
        assert(control.results[1]==UNI_CANCEL_READ_DEADLINE);
    }
    if (mode=='a') assert(trace_guards==2 && control.results[0]==1 && control.results[1]==1);
    if (mode=='u') {
        assert(!trace_guards && !uni_pool.started);
        assert(control.results[0]==INT_MIN && control.results[1]==UNI_CANCEL_READ_FAILED);
    }
    if (mode=='v') {
        assert(!trace_guards && !uni_pool.started);
        assert(control.results[0]==1 && control.results[1]==INT_MIN);
    }
    if (mode=='b') {
        assert(trace_guards==0 && !uni_pool.started);
        assert(trace_sent && control.results[0]==UNI_CANCEL_READ_CANCELLED);
        assert(control.results[1]==UNI_CANCEL_READ_CANCELLED);
    }
    if (trace_race) {
        assert(trace_peer && trace_sent);
        assert(control.results[0]==UNI_CANCEL_READ_CANCELLED && control.results[1]==UNI_CANCEL_READ_CANCELLED);
    }
    uni_cancel_read_close(&wake);
    return result;
}
'''


# Signal or expire the deadline after one or both real identity queries, while
# the caller still owns both frames and before any worker can be started.
GUARD = r'''
#include <assert.h>
#include <time.h>
#include <sys/stat.h>
UNI_RUNTIME_STORAGE struct timespec *trace_deadline;
UNI_RUNTIME_STORAGE uni_cancel_read_wake *trace_wake;
static int trace_lookup(int file, struct stat *info) {
    int result=fstat(file,info);
    if (++trace_queries==1) {
        assert(result==0);
        if (trace_guard=='i') assert(uni_cancel_read_signal(trace_wake)==0);
        if (trace_guard=='j') *trace_deadline=(struct timespec){0,0};
    }
    return result;
}
#define fstat trace_lookup
'''
AFTER_GUARD = r'''
#undef fstat
    ++trace_guards;
    /* A wake after the first observed expiry cannot change this pair. */
    if (trace_guard=='j') assert(uni_cancel_read_signal(trace_wake)==0);
    if (trace_guard=='s' || (trace_guard=='l' && trace_guards==2)) assert(uni_cancel_read_signal(trace_wake)==0);
    if (trace_guard=='e' || (trace_guard=='t' && trace_guards==2)
            || (trace_guard=='h' && trace_guards==3)) *trace_deadline=(struct timespec){0,0};
'''


# Hold either thunk before its wake check until its peer has read a byte.
# This also proves a real worker saw the caller's control across units.
TRACE = r'''
#include <assert.h>
UNI_RUNTIME_STORAGE int trace_guard, trace_guards, trace_queries;
UNI_RUNTIME_STORAGE int trace_race, trace_worker_first, trace_between, trace_peer, trace_sent;
'''
BEFORE = r'''
    if (trace_race && !slot.control->stopped) {
        assert(uni_running && uni_running->index==slot.index);
        if (slot.index!=trace_worker_first) {
            __atomic_store_n(&trace_peer,1,__ATOMIC_RELEASE);
            while (!__atomic_load_n(&trace_sent,__ATOMIC_ACQUIRE)) UNI_POOL_YIELD();
        } else {
            while (!__atomic_load_n(&trace_peer,__ATOMIC_ACQUIRE)) UNI_POOL_YIELD();
        }
    }
'''
AFTER = r'''
    if ((trace_guard=='i' || trace_guard=='j') && !trace_sent) {
        assert(!uni_running && !uni_pool.started && trace_queries==1);
        assert(count==(trace_guard=='i' ? UNI_CANCEL_READ_CANCELLED : UNI_CANCEL_READ_DEADLINE));
        if (slot.index) trace_sent=1;
    }
    /* The third guard sees a hard link. The deadline elapsed during
       identity lookup. A later wake must not change the second outcome. */
    if (trace_guard=='h' && trace_guards==3) {
        assert(!uni_running && count==UNI_CANCEL_READ_DEADLINE);
        if (!slot.index) {
            assert(!trace_sent && uni_cancel_read_signal(slot.control->wake)==0);
            trace_sent=1;
        } else assert(trace_sent);
    }
    /* With one thread there is no queue. Signal after the first actual
       read and require the second call to observe the stop in source order. */
    if (trace_between && !slot.control->stopped) {
        assert(!uni_running && !uni_pool.started);
        if (!slot.index) {
            assert(!trace_sent && count==1);
            assert(uni_cancel_read_signal(slot.control->wake)==0);
            trace_sent=1;
        } else assert(trace_sent && count==UNI_CANCEL_READ_CANCELLED);
    }
    if (trace_race && !slot.control->stopped) {
        if (slot.index==trace_worker_first) {
            assert(count==1 && uni_cancel_read_signal(slot.control->wake)==0);
            __atomic_store_n(&trace_sent,1,__ATOMIC_RELEASE);
        } else assert(count==UNI_CANCEL_READ_CANCELLED);
    }
'''


class TaskFileCancelLoweringTests(unittest.TestCase):
    def generate(self, fixture, pair=True, cancel=True):
        with patch.object(backend, 'TASK_FILE_PAIR_EXPERIMENT', pair), \
                patch.object(backend, 'TASK_FILE_CANCEL_EXPERIMENT', cancel):
            emitter = backend.CBackend(checked(fixture))
            source, _ = emitter.generate()
        return emitter, source

    def test_requires_both_private_switches(self):
        for pair in (False, True):
            for cancel in (False, True):
                emitter, source = self.generate(BRANCHES, pair, cancel)
                for header in ('c_cancel_file_read.h', 'c_task_file_cancel.h'):
                    self.assertEqual(header in emitter.runtime_headers, pair and cancel)
                self.assertEqual('uni_task_file_requested' in source, pair and cancel)
                self.assertEqual('uni_task_file_prepare(' in source, pair and cancel)

    @unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'POSIX cancellable pair probe')
    def test_split_units_retain_rights_and_keep_unpaired_reads_ordinary(self):
        normal = '98 121\n99 120\n97 120\n'
        stopped = 'Error.ReadFailed\n0 0\n' * 2 + '97 120\n'
        race = 'Error.ReadFailed\n98 0\n' * 2 + '97 120\n'
        worker_first = 'Error.ReadFailed\n0 121\n' * 2 + '97 120\n'
        # Stop just the second iteration, after fresh descriptor queries.
        # Neither an old successful result nor a third guard may survive.
        interrupted = '97 122\n120\nError.ReadFailed\n'
        for fixture, threads, cases in (
            (OFFSETS, 2, {'l': interrupted, 't': interrupted,
                          'h': '97 122\n120\n98 120\n120\nError.ReadFailed\n'}),
            (BRANCHES, 1, {'n': normal, 'c': stopped, 'd': stopped, 'b': race}),
            (BRANCHES, 2, {'n': normal, 'a': normal, 'c': stopped, 'd': stopped, 'w': race,
                           'p': worker_first, 's': stopped, 'e': stopped, 'i': stopped, 'j': stopped}),
            (RIGHTS, 2, {'r': 'Error.NoReadRight\n0 0\n' * 2, 'u': 'Error.NoReadRight\n0 120\n' * 2}),
            (RIGHTS, 2, {'v': 'Error.NoReadRight\n120 0\nError.NoReadRight\n121 0\n'}),
        ):
            with self.subTest(fixture=fixture.name, threads=threads), tempfile.TemporaryDirectory() as temp:
                folder = Path(temp)
                (folder / 'left').write_bytes(b'abc')
                (folder / 'right').write_bytes(b'xyz')
                if 'h' in cases:
                    (folder / 'alias').hardlink_to(folder / 'left')
                if 'v' in cases:
                    # Put the denied capability second. Its invalid offset must
                    # still lose to NoReadRight, after the first cursor advanced.
                    swapped = folder / 'swapped.crk'
                    swapped.write_text(fixture.read_text().replace('host, mut left, mut right,',
                                                                   'host, mut right, mut left,'))
                    fixture = swapped
                emitter, _ = self.generate(fixture)
                for marker, code in [('#define UNI_TASK_FILE_IDENTITY_SUPPORTED 1', GUARD),
                                     ('errno=saved;', AFTER_GUARD),
                                     ('static inline int uni_task_file_input(', TRACE),
                                     ('int count = slot.control->stopped', BEFORE),
                                     ('slot.control->results[slot.index] = count;', AFTER)]:
                    self.assertEqual(emitter.native_header.count(marker), 1)
                    emitter.native_header = emitter.native_header.replace(marker, code + marker)
                emitter.native_entry = emitter.native_entry.replace('int main(void)', 'int original(void)') + HOST
                target = native_build.host_target()
                flags = [shutil.which('clang'), '-std=c11', '-O2', *target.thread_options(threads)]
                objects = native_build.build_objects(emitter, folder, flags)
                binary = folder / target.program_name
                subprocess.run([*flags, *objects, '-o', binary, *target.link_options(), *target.math_library()],
                               check=True, timeout=60)
                for mode, expected in cases.items():
                    with self.subTest(mode=mode):
                        result = subprocess.run([binary, mode], cwd=folder, capture_output=True,
                                                text=True, timeout=15)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout, expected)
