"""Exercise the local file-pair dispatch seam with the actual native pool."""
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

FIXTURE = r'''
#define _DEFAULT_SOURCE 1
#define _CRT_SECURE_NO_WARNINGS 1
/* Simulate thread creation failing without relying on process resource limits.
   The pool must still complete both tasks on its caller. */
#if defined(FAIL_WORKER_START)
#include <errno.h>
#include <pthread.h>
static int fail_pthread_create(pthread_t *thread, const pthread_attr_t *attr,
                               void *(*run)(void *), void *arg) {
    (void)thread; (void)attr; (void)run; (void)arg;
    return EAGAIN;
}
#define pthread_create fail_pthread_create
#endif
#ifdef PAUSE_PUBLICATION
static int pause_worker, published, resumed;
static _Thread_local int pause_this_task;
#endif
#include "c_runtime.h"
#undef pthread_create
#include <assert.h>
#include <fcntl.h>
#ifdef _WIN32
#include <io.h>
#define file_open _open
#define file_close _close
#define file_dup _dup
#define file_read _read
#define file_seek _lseek
#define OPEN_READ (_O_RDONLY|_O_BINARY)
#define OPEN_WRITE (_O_WRONLY|_O_BINARY)
#else
#include <unistd.h>
#define file_open open
#define file_close close
#define file_dup dup
#define file_read read
#define file_seek lseek
#define OPEN_READ O_RDONLY
#define OPEN_WRITE O_WRONLY
#endif

/* Count only the guard's identity queries, while still asking the real host. */
static unsigned lookups;
#if !defined(_WIN32) && (defined(__linux__) || defined(__APPLE__))
#include <sys/stat.h>
#if defined(SIMULATE_UNSUPPORTED_IDENTITY)
#undef __linux__
#undef __APPLE__
#define POSIX_IDENTITY 0
#else
static int counted_fstat(int file, struct stat *info) { ++lookups; return fstat(file,info); }
#define fstat counted_fstat
#define POSIX_IDENTITY 1
#endif
#else
#define POSIX_IDENTITY 0
#endif
#include "c_task_file_identity.h"
#undef fstat
#if POSIX_IDENTITY && UNI_THREADS >= 2 && !defined(UNI_MEMORY_LIMIT)
#define EXPECT_POOL 1
#else
#define EXPECT_POOL 0
#endif

typedef struct read_frame {
    uni_task task;
    int file, may_read, ordinal, parallel, wait_for_peer;
    struct read_frame *peer;
    int started, completed, result;
    unsigned char byte;
} read_frame;
static int order;
#if EXPECT_POOL
static pthread_t caller;
#ifndef FAIL_WORKER_START

static void wait_for(int *flag) {
    while (!__atomic_load_n(flag,__ATOMIC_ACQUIRE)) UNI_POOL_YIELD();
}
#endif
#endif

static void run_read(uni_task *task) {
    read_frame *frame=(read_frame *)task;
#if EXPECT_POOL
    if (frame->parallel) {
        assert(uni_running==task);
#ifdef FAIL_WORKER_START
        assert(pthread_equal(pthread_self(),caller));
        assert(order++==frame->ordinal);
#else
        /* The caller runs the first; keep it busy until the other worker
           starts. A subprocess timeout makes a missing worker fail the test. */
        assert(!!pthread_equal(pthread_self(),caller)==(frame->ordinal==0));
        __atomic_store_n(&frame->started,1,__ATOMIC_RELEASE);
        if (!frame->ordinal) wait_for(&frame->peer->started);
#ifdef PAUSE_PUBLICATION
        if (frame->ordinal) pause_this_task=pause_worker;
        else if (pause_worker) wait_for(&published);
#endif
        if (frame->wait_for_peer) wait_for(&frame->peer->task.ended);
#endif
    } else
#endif
    {
        assert(!uni_running && !frame->parallel);
        assert(order++==frame->ordinal);
    }
    /* A typed result is private to the frame, as with generated task thunks.
       -2 models denial by FileAccess rights, -1 is the real read failure. */
    frame->result=frame->may_read ? file_read(frame->file,&frame->byte,1) : -2;
    frame->completed=1;
}

static void dispatch(read_frame *first, read_frame *second, int executor, int parallel) {
    first->task.run=second->task.run=run_read;
    first->peer=second; second->peer=first;
    first->ordinal=0; second->ordinal=1;
    first->parallel=second->parallel=parallel;
    order=0;
    uni_task_file_pair(&first->task,first->file,&second->task,second->file,executor);
    assert(first->completed && second->completed);
#ifdef FAIL_WORKER_START
    assert(order==2);
#else
    assert(order==(parallel ? 0 : 2));
#endif
}

static void fallback(int left, int right, int executor, unsigned queries, unsigned char a, unsigned char b) {
    read_frame first={.file=left,.may_read=1}, second={.file=right,.may_read=1};
    unsigned before=lookups;
    dispatch(&first,&second,executor,0);
    assert(lookups-before==queries);
    assert(first.result==1 && first.byte==a && second.result==1 && second.byte==b);
}

#if (defined(TEST_HANDOFF) || defined(TEST_QUEUE_PRESSURE)) && EXPECT_POOL
typedef struct {
    uni_task task;
    int file, worker;
    unsigned char byte;
} trial_frame;

static void trial_read(uni_task *task) {
    trial_frame *frame=(trial_frame *)task;
    frame->worker=!pthread_equal(pthread_self(),caller);
    assert(pread(frame->file,&frame->byte,1,0)==1);
}

/* No worker barrier. Exercise caller reclamation and repeated stack reuse. */
static void trial_pair(int left, int right, int caller_only) {
    trial_frame a={.task.run=trial_read,.file=left};
    trial_frame b={.task.run=trial_read,.file=right};
    unsigned before=lookups;
    uni_task_file_pair(&a.task,left,&b.task,right,1);
    assert(lookups==before+2 && a.byte=='a' && b.byte=='x');
    assert(!a.worker && (!caller_only || !b.worker));
    assert(a.task.ended && b.task.ended && b.task.state==2);
}
#endif

#ifdef TEST_QUEUE_PRESSURE
static int parked, release_worker, first_fd, second_fd;

static void hold_worker(uni_task *task) {
    assert(!pthread_equal(pthread_self(),caller));
    __atomic_store_n(&parked,1,__ATOMIC_RELEASE);
    wait_for(&release_worker);
}

static unsigned observed[UNI_TASK_QUEUE+2], runs;
static void record_index(uni_task *task) {
    assert(pthread_equal(pthread_self(),caller));
    assert(runs < UNI_TASK_QUEUE+2);
    observed[runs++]=task->index;
}

static void repeated_pairs(uni_task *task) {
    wait_for(&parked);
    /* One outer slot is occupied. Fill the rest across the end of the
       ring, leaving two unqueued tasks to run before reclamation. */
    uni_task frames[UNI_TASK_QUEUE+2]={0};
    uni_task *batch[UNI_TASK_QUEUE+2];
    for (unsigned i=0; i<UNI_TASK_QUEUE+2; ++i) {
        frames[i].run=record_index;
        batch[i]=&frames[i];
    }
    uni_task_group(batch,UNI_TASK_QUEUE+2,1);
    assert(runs==UNI_TASK_QUEUE+2 && observed[0]==0);
    assert(observed[1]==UNI_TASK_QUEUE && observed[2]==UNI_TASK_QUEUE+1);
    for (unsigned i=1; i<UNI_TASK_QUEUE; ++i) {
        assert(observed[i+2]==UNI_TASK_QUEUE-i);
        assert(frames[i].state==2 && frames[i].ended);
    }
    /* A third outer task must stay queued while the caller takes back
       every nested read. The ring starts near its end to exercise wrap. */
    for (unsigned i=0; i<=UNI_TASK_QUEUE; ++i) {
        trial_pair(first_fd,second_fd,1);
        UNI_POOL_LOCK();
        assert(uni_pool.count==1 && uni_pool.queue[uni_pool.head]==task->batch[2]);
        UNI_POOL_UNLOCK();
    }
    __atomic_store_n(&release_worker,1,__ATOMIC_RELEASE);
}

static void finish_outer(uni_task *task) {
    assert(__atomic_load_n(&release_worker,__ATOMIC_ACQUIRE));
}
#endif

int main(void) {
    int left=file_open("left",OPEN_READ), right=file_open("right",OPEN_READ);
    assert(left>=0 && right>=0);
    int shared=file_dup(left);
    assert(shared>=0);

    /* Even two separate handles may share one open-file position. */
    fallback(left,shared,1,EXPECT_POOL ? 2 : 0,'a','b');
    assert(file_seek(left,0,SEEK_SET)==0);
    fallback(left,right,0,0,'a','x');
    assert(file_seek(left,0,SEEK_SET)==0 && file_seek(right,0,SEEK_SET)==0);
#if POSIX_IDENTITY
    int alias=file_open("alias",OPEN_READ);
    assert(alias>=0);
    fallback(left,alias,1,EXPECT_POOL ? 2 : 0,'a','a');
    assert(file_close(alias)==0 && file_seek(left,0,SEEK_SET)==0);
    int closed=file_dup(left);
    assert(closed>=0 && file_close(closed)==0);
    read_frame bad={.file=closed,.may_read=1}, good={.file=left,.may_read=1};
    unsigned failed_lookup=lookups;
    dispatch(&bad,&good,1,0);
    assert(lookups-failed_lookup==(EXPECT_POOL ? 1u : 0u));
    assert(bad.result==-1 && good.result==1 && good.byte=='a');
    assert(file_seek(left,0,SEEK_SET)==0);
#endif
    assert(!uni_pool.started);

#if EXPECT_POOL
    caller=pthread_self();
#ifdef TEST_QUEUE_PRESSURE
    first_fd=left; second_fd=right;
    uni_pool.head=UNI_TASK_QUEUE-5;
    uni_task outer={.run=repeated_pairs}, busy={.run=hold_worker}, last={.run=finish_outer};
    uni_task *batch[]={&outer,&busy,&last};
    uni_task_group(batch,3,1);
    assert(outer.ended && busy.ended && last.ended);
#endif
    read_frame one={.file=left,.may_read=1};
    read_frame two={.file=right,.may_read=1,.wait_for_peer=1};
    unsigned distinct_lookups=lookups;
    dispatch(&one,&two,1,1);
    assert(lookups-distinct_lookups==2 && uni_pool.started);
    assert(one.result==1 && one.byte=='a' && two.result==1 && two.byte=='x');
    assert(file_seek(left,0,SEEK_SET)==0 && file_seek(right,0,SEEK_SET)==0);

    int unreadable=file_open("left",OPEN_WRITE);
    assert(unreadable>=0);
    /* A real failure in the first task must not prevent the second read.
       Force that read to finish after the first task has ended. */
    read_frame a={.file=unreadable,.may_read=1};
    read_frame b={.file=right,.may_read=1,.wait_for_peer=1};
    unsigned before=lookups;
    dispatch(&a,&b,1,1);
    assert(lookups-before==2 && uni_pool.started);
    assert(a.result==-1 && b.result==1 && b.byte=='x');
    assert(a.task.ended && b.task.ended);

    /* Force reverse completion when a worker is available. Each error stays
       in its source-order frame, ready before the first implicit join. */
    read_frame c={.file=unreadable,.may_read=1,.wait_for_peer=1};
    read_frame d={.file=right,.may_read=0};
    dispatch(&c,&d,1,1);
    assert(c.result==-1 && d.result==-2 && c.task.ended && d.task.ended);
    assert(file_close(unreadable)==0);
#ifdef PAUSE_PUBLICATION
    /* Pause after publication and reuse the frame before worker teardown. */
    pause_worker=1;
    read_frame e={.file=left,.may_read=1}, f={.file=right,.may_read=1};
    dispatch(&e,&f,1,1);
    assert(e.result==1 && e.byte=='a' && f.result==1 && f.byte=='y');
    assert(f.task.ended && f.task.state==2);
    f.task.state=42;
#ifdef TEST_HANDOFF
    /* The worker is still parked after its previous completion. */
    trial_pair(left,right,1);
#endif
    __atomic_store_n(&pause_worker,0,__ATOMIC_RELEASE);
    wait_for(&resumed);
    assert(f.task.state==42);
    assert(file_seek(left,0,SEEK_SET)==0);
#endif

#ifdef TEST_HANDOFF
    for (unsigned i=0; i<512; ++i) trial_pair(left,right,0);
#endif
    /* An existing pool must not admit aliased or invalid descriptors either,
       or change how a disabled executor is handled. */
    fallback(left,shared,1,2,'a','b');
    assert(file_seek(left,0,SEEK_SET)==0 && file_seek(right,0,SEEK_SET)==0);
    fallback(left,right,0,0,'a','x');
    assert(file_seek(left,0,SEEK_SET)==0);
    closed=file_dup(left);
    assert(closed>=0 && file_close(closed)==0);
    read_frame valid={.file=left,.may_read=1}, invalid={.file=closed,.may_read=1};
    before=lookups;
    dispatch(&valid,&invalid,1,0);
    assert(lookups-before==2);
    assert(valid.result==1 && valid.byte=='a' && invalid.result==-1);
#else
    /* Unsupported, one-thread and memory-limited builds do no guard lookups. */
    fallback(left,right,1,0,'a','x');
    assert(!uni_pool.started);
#endif
    assert(file_close(left)==0 && file_close(right)==0 && file_close(shared)==0);
    return 0;
}
'''


class TaskFileDispatchTests(unittest.TestCase):
    def test_guarded_pair_uses_pool_only_when_allowed(self):
        self.check_dispatch()

    @unittest.skipUnless(sys.platform == 'linux', 'Linux benchmark experiment')
    def test_completion_experiment(self):
        publish = runpy.run_path(str(ROOT / 'benchmarks/paired-file-read/completion.py'))['publish_completion']
        source = (ROOT / 'runtime/c/c_runtime.h').read_text(encoding='utf-8')
        for fast in (False, True):
            with self.subTest(fast=fast):
                self.check_dispatch(publish(source, fast_join=fast))
        release = '__atomic_store_n(&task->state, 2, __ATOMIC_RELEASE);'
        paused = publish(source, fast_join=True).replace(release, release + """
        if (pause_this_task) {
            __atomic_store_n(&published, 1, __ATOMIC_RELEASE);
            while (__atomic_load_n(&pause_worker, __ATOMIC_ACQUIRE)) UNI_POOL_YIELD();
        }""").replace('UNI_POOL_WAKE_ALL(done);', """UNI_POOL_WAKE_ALL(done);
        if (__atomic_load_n(&published, __ATOMIC_ACQUIRE))
            __atomic_store_n(&resumed, 1, __ATOMIC_RELEASE);""")
        self.check_dispatch(paused, pause=True)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux semaphore handoff experiment')
    def test_single_handoff(self):
        module = runpy.run_path(str(ROOT / 'benchmarks/paired-file-read/completion.py'))
        source = (ROOT / 'runtime/c/c_runtime.h').read_text(encoding='utf-8')
        runtime = module['single_handoff'](source)
        self.check_dispatch(runtime, handoff=True)
        publication = 'if (sem_post(&handoff.complete)) __builtin_trap();'
        self.assertEqual(runtime.count(publication), 1)
        paused = runtime.replace(publication, publication + """
        if (pause_this_task) {
            __atomic_store_n(&published, 1, __ATOMIC_RELEASE);
            while (__atomic_load_n(&pause_worker, __ATOMIC_ACQUIRE)) UNI_POOL_YIELD();
            __atomic_store_n(&resumed, 1, __ATOMIC_RELEASE);
        }""")
        self.check_dispatch(paused, pause=True, handoff=True)

    def check_dispatch(self, runtime=None, pause=False, handoff=False):
        compiler = shutil.which('clang') or shutil.which('cc')
        if not compiler:
            self.skipTest('native C compiler unavailable')
        posix = sys.platform in ('linux', 'darwin')
        variants = [('-DUNI_THREADS=2',), ('-DUNI_THREADS=1',),
                    ('-DUNI_THREADS=2', '-DUNI_MEMORY_LIMIT=65536ULL')]
        if posix:
            variants.extend([('-DUNI_THREADS=2', '-DFAIL_WORKER_START'),
                             ('-DUNI_THREADS=2', '-DSIMULATE_UNSUPPORTED_IDENTITY')])
        if posix and runtime is None:
            variants.append(('-DUNI_THREADS=2', '-DTEST_QUEUE_PRESSURE', '-O2'))
        if pause:
            variants = [('-DUNI_THREADS=2', '-DPAUSE_PUBLICATION')]
        if handoff:
            variants = [(*flags, '-DTEST_HANDOFF', '-O2') for flags in variants]
        for flags in variants:
            with self.subTest(flags=flags), tempfile.TemporaryDirectory() as temp:
                folder = Path(temp)
                if runtime:
                    (folder / 'c_runtime.h').write_text(runtime, encoding='utf-8')
                (folder / 'left').write_bytes(b'abc')
                (folder / 'right').write_bytes(b'xyz')
                if posix:
                    (folder / 'alias').hardlink_to(folder / 'left')
                source, binary = folder / 'dispatch.c', folder / 'dispatch.exe'
                source.write_text(FIXTURE, encoding='utf-8')
                command = [compiler, '-std=c11', '-Wall', '-Werror', '-I', str(ROOT / 'runtime/c'),
                           *flags, str(source), '-o', str(binary)]
                if sys.platform != 'win32': command.append('-pthread')
                built = subprocess.run(command, capture_output=True, text=True, timeout=30)
                self.assertEqual(built.returncode, 0, built.stderr)
                run = subprocess.run([str(binary)], cwd=folder, capture_output=True, text=True, timeout=15)
                self.assertEqual(run.returncode, 0, run.stderr)
