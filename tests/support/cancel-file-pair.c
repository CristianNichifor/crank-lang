#define _DEFAULT_SOURCE 1
#define _DARWIN_C_SOURCE 1
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <sched.h>
#include <time.h>
#include <stdatomic.h>
#include <sys/stat.h>
#include <unistd.h>

#ifdef FAIL_WORKER_START
static int refuse(pthread_t *thread, const pthread_attr_t *attr, void *(*run)(void *), void *arg) {
    (void)thread; (void)attr; (void)run; (void)arg;
    return EAGAIN;
}
#define pthread_create refuse
#endif
#include "c_runtime.h"
#undef pthread_create

/* Instrument only host call boundaries, keeping the real guard, wait,
   caller reclamation and join. A subprocess watchdog bounds every barrier. */
static int queries, fail_query;
static void (*after_lookup)(void);
static int counted_stat(int file, struct stat *info) {
    if (++queries == fail_query) {
        errno=EIO;
        return -1;
    }
    int result=fstat(file,info);
    if (after_lookup) after_lookup();
    return result;
}
#define fstat counted_stat
#include "c_task_file_identity.h"
#undef fstat

static atomic_int fake_seconds;
static int observed_clock(clockid_t clock, struct timespec *now) {
    if (!fake_seconds) return clock_gettime(clock,now);
    assert(clock==CLOCK_MONOTONIC);
    *now=(struct timespec){fake_seconds,0};
    return 0;
}
static ssize_t observed_input(int, void *, size_t, int, off_t);
static int observed_poll(struct pollfd *, nfds_t, int);
#define clock_gettime observed_clock
#define read(file, into, capacity) observed_input(file, into, capacity, 0, 0)
#define pread(file, into, capacity, at) observed_input(file, into, capacity, 1, at)
#define poll observed_poll
#include "c_cancel_file_read.h"
#undef clock_gettime
#undef read
#undef pread
#undef poll
#include "cancel.h"

#if UNI_THREADS >= 2 && !defined(UNI_MEMORY_LIMIT)
#define GUARD 1
#else
#define GUARD 0
#endif
#if GUARD && !defined(FAIL_WORKER_START)
#define WORKER 1
#else
#define WORKER 0
#endif

static uni_cancel_read_wake wake;
static pthread_t caller;
static atomic_int reads, peer_ready, cancel_sent, peer_returned;
static int left;
static enum { NORMAL, BETWEEN, INTERRUPTED, BEFORE_PEER, IN_FLIGHT, EXPIRE, AFTER_ERROR, REUSED } mode;

#if GUARD
static void expire_in_guard(void) {
    after_lookup=NULL;
    fake_seconds=13;
}

static void stop_in_guard(void) {
    after_lookup=NULL;
    assert(uni_cancel_read_signal(&wake)==0);
}
#endif

static int observed_poll(struct pollfd *waits, nfds_t count, int timeout) {
    if (mode == BEFORE_PEER && !pthread_equal(pthread_self(),caller) && count == 1) {
        atomic_store(&peer_ready,1);
        while (!atomic_load(&cancel_sent)) sched_yield();
    }
    return poll(waits,count,timeout);
}

static ssize_t observed_input(int file, void *buffer, size_t capacity, int positioned, off_t at) {
    atomic_fetch_add(&reads,1);
    if (mode == INTERRUPTED && file == left) {
        assert(uni_cancel_read_signal(&wake)==0);
        errno=EINTR;
        return -1;
    }
    ssize_t n=positioned ? pread(file,buffer,capacity,at) : read(file,buffer,capacity);
    if (mode == NORMAL) return n;
    if (mode == REUSED) {
        assert(pthread_equal(pthread_self(),caller));
#if UNI_THREADS
        assert(!uni_running);
#endif
        return n;
    }
    if (mode == AFTER_ERROR) {
        assert(n<0 && errno==EBADF);
        assert(uni_cancel_read_signal(&wake)==0);
        errno=EBADF;
        return n;
    }
    if (mode == EXPIRE) {
        assert(file==left);
        fake_seconds=13;
        return n;
    }
    if (file == left) {
        assert(pthread_equal(pthread_self(),caller));
        if (mode == IN_FLIGHT || mode == BEFORE_PEER)
            while (!atomic_load(&peer_ready)) sched_yield();
        assert(uni_cancel_read_signal(&wake)==0);
        atomic_store(&cancel_sent,1);
    } else {
#if WORKER
        assert(mode==IN_FLIGHT && !pthread_equal(pthread_self(),caller));
        /* Bytes are committed but the worker still owns its frame. Wait for
           the caller's thunk to end before publishing the second result. */
        atomic_store(&peer_ready,1);
        assert(uni_running && uni_running->index==1);
        while (!__atomic_load_n(&uni_running->batch[0]->ended,__ATOMIC_ACQUIRE)) sched_yield();
        assert(atomic_load(&cancel_sent));
        atomic_store(&peer_returned,1);
#else
        assert(0);
#endif
    }
    return n;
}

static void reset(int right) {
    assert(lseek(left,0,SEEK_SET)==0 && lseek(right,0,SEEK_SET)==0);
    uni_cancel_read_close(&wake);
    assert(uni_cancel_read_open(&wake)==0);
    queries=reads=peer_ready=cancel_sent=peer_returned=0;
}

static void test_positioned(int right) {
    uint8_t a[2]={42,43}, b[2]={44,45};
    probe_read first={left,a,1,1,2}, second={right,b,1,1,0};

    /* Both offsets are explicit, even zero. Neither changes a nonzero cursor. */
    reset(right);
    mode=NORMAL;
    assert(lseek(left,1,SEEK_SET)==1 && lseek(right,1,SEEK_SET)==1);
    probe_results r=probe_pair(&wake,NULL,first,second,1);
    assert(r.first==1 && r.second==1 && reads==2 && queries==2*GUARD);
    assert(a[0]=='c' && b[0]=='x' && lseek(left,0,SEEK_CUR)==1 && lseek(right,0,SEEK_CUR)==1);

    /* A rejected offset is a failure of one task. The other still reaches EOF. */
    reset(right);
    first.offset=UINT64_MAX;
    second.offset=3;
    r=probe_pair(&wake,NULL,first,second,1);
    assert(r.first==UNI_CANCEL_READ_FAILED && probe_join(r)==r.first && r.second==0 && reads==1);
    assert(a[0]=='c' && b[0]=='x');

    /* A FIFO cannot serve pread. Its open writer must not stall the caller. */
    reset(right);
    int ends[2];
    assert(pipe(ends)==0);
    first.file=ends[0];
    first.offset=0;
    second.offset=1;
    r=probe_pair(&wake,NULL,first,second,1);
    assert(r.first==UNI_CANCEL_READ_FAILED && r.second==1 && reads==1 && queries==GUARD);
    assert(b[0]=='y' && lseek(right,0,SEEK_CUR)==0);
    assert(close(ends[0])==0 && close(ends[1])==0);

    /* A shared file description forces caller fallback even for mixed calls. */
    reset(right);
    mode=REUSED;
    int alias=dup(left);
    assert(alias>=0);
    first.file=left;
    first.offset=2;
    r=probe_pair(&wake,NULL,first,(probe_read){alias,b,1,0,0},1);
    assert(r.first==1 && r.second==1 && a[0]=='c' && b[0]=='a');
    assert(queries==2*GUARD && reads==2 && lseek(alias,0,SEEK_CUR)==1);
    assert(close(alias)==0);

    /* An interrupted pread rechecks the wake before retrying. */
    reset(right);
    mode=INTERRUPTED;
    r=probe_pair(&wake,NULL,first,second,0);
    assert(r.first==UNI_CANCEL_READ_CANCELLED && r.second==r.first && reads==1);

    reset(right);
    mode=EXPIRE;
    const struct timespec deadline={13,0};
    fake_seconds=12;
    r=probe_pair(&wake,&deadline,first,second,0);
    fake_seconds=0;
    assert(r.first==1 && r.second==UNI_CANCEL_READ_DEADLINE && reads==1);
    assert(a[0]=='c' && b[0]=='a');

    /* A worker that already read its byte must publish it before returning.
       On caller fallback the second task sees the wake before its syscall. */
    reset(right);
    mode=WORKER ? IN_FLIGHT : BETWEEN;
    r=probe_pair(&wake,NULL,first,second,1);
    assert(r.first==1 && a[0]=='c' && reads==1+WORKER && peer_returned==WORKER);
    assert(r.second==(WORKER ? 1 : UNI_CANCEL_READ_CANCELLED) && b[0]==(WORKER ? 'y' : 'a'));
    assert(lseek(left,0,SEEK_CUR)==0 && lseek(right,0,SEEK_CUR)==0);
    assert(a[1]==43 && b[1]==45);
}

int main(void) {
    caller=pthread_self();
    left=open("left",O_RDONLY);
    int right=open("right",O_RDONLY);
    assert(left>=0 && right>=0 && uni_cancel_read_open(&wake)==0);
    uint8_t a[2]={42,43}, b[2]={44,45};
    probe_read first={left,a,1,0,0}, second={right,b,1,0,0};
    const struct timespec expired={0,0};
    probe_results r=probe_pair(&wake,&expired,first,second,1);
    assert(r.first==UNI_CANCEL_READ_DEADLINE && r.second==r.first);
    assert(uni_cancel_read_signal(&wake)==0);
    r=probe_pair(&wake,&expired,first,second,1);
    assert(r.first==UNI_CANCEL_READ_CANCELLED && r.second==r.first);
    assert(!queries && !reads && a[0]==42 && b[0]==44);
#if UNI_THREADS
    assert(!uni_pool.started);
#endif
    /* Disabled executor and a shared open description always run in order.
       The first read observes a successful byte. The second sees the wake. */
    for (int enabled=0; enabled<=1; ++enabled) {
        reset(right);
        int alias=dup(left);
        assert(alias>=0);
        probe_read other=enabled ? (probe_read){alias,b,1,0,0} : second;
        mode=BETWEEN;
        r=probe_pair(&wake,NULL,first,other,enabled);
        assert(r.first==1 && r.second==UNI_CANCEL_READ_CANCELLED && probe_join(r)==r.second);
        assert(reads==1 && queries==(enabled && GUARD ? 2 : 0));
        assert(a[0]=='a' && b[0]==44 && lseek(alias,0,SEEK_CUR)==1 && lseek(right,0,SEEK_CUR)==0);
        close(alias);
    }
    /* The shared cursor has one byte left. Signal between the short read
       and its return. Keep that byte and never retry or touch the alias. */
    reset(right);
    int alias=dup(left);
    assert(alias>=0 && lseek(alias,2,SEEK_SET)==2);
    mode=BETWEEN;
    r=probe_pair(&wake,NULL,(probe_read){left,a,2,0,0},(probe_read){alias,b,2,0,0},1);
    assert(queries==2*GUARD && reads==1 && r.first==1 && r.second==UNI_CANCEL_READ_CANCELLED);
    assert(a[0]=='c' && a[1]==43 && b[0]==44 && b[1]==45);
    assert(lseek(alias,0,SEEK_CUR)==3 && close(alias)==0);
#if UNI_THREADS
    assert(!uni_pool.started);
#endif
    reset(right);
    mode=EXPIRE;
    const struct timespec deadline={13,0};
    fake_seconds=12;
    r=probe_pair(&wake,&deadline,first,second,0);
    fake_seconds=0;
    assert(!queries && reads==1 && r.first==1 && r.second==UNI_CANCEL_READ_DEADLINE);
    assert(a[0]=='a' && b[0]==44 && lseek(right,0,SEEK_CUR)==0);

    reset(right);
    mode=INTERRUPTED;
    r=probe_pair(&wake,NULL,first,second,0);
    assert(r.first==UNI_CANCEL_READ_CANCELLED && r.second==r.first && reads==1);
    assert(lseek(left,0,SEEK_CUR)==0 && lseek(right,0,SEEK_CUR)==0);

#if GUARD
    /* Either failed identity query must preserve caller order. The first
       successful read cancels the second before it can touch the file. */
    for (fail_query=1; fail_query<=2; ++fail_query) {
        reset(right);
        mode=BETWEEN;
        r=probe_pair(&wake,NULL,first,second,1);
        assert(queries==fail_query && !uni_pool.started && reads==1);
        assert(r.first==1 && r.second==UNI_CANCEL_READ_CANCELLED);
        assert(a[0]=='a' && b[0]==44 && lseek(right,0,SEEK_CUR)==0);
    }
    fail_query=0;

    /* The initial check cannot authorize either syscall after a stop. */
    reset(right);
    mode=NORMAL;
    fake_seconds=12;
    after_lookup=expire_in_guard;
    r=probe_pair(&wake,&deadline,first,second,1);
    fake_seconds=0;
    assert(queries==2 && !reads && r.first==UNI_CANCEL_READ_DEADLINE && r.second==r.first);
    assert(lseek(left,0,SEEK_CUR)==0 && lseek(right,0,SEEK_CUR)==0);

    reset(right);
    after_lookup=stop_in_guard;
    r=probe_pair(&wake,NULL,first,second,1);
    assert(queries==2 && !reads && r.first==UNI_CANCEL_READ_CANCELLED && r.second==r.first);
    assert(lseek(left,0,SEEK_CUR)==0 && lseek(right,0,SEEK_CUR)==0);
#endif

    reset(right);
    mode=WORKER ? BEFORE_PEER : BETWEEN;
    r=probe_pair(&wake,NULL,first,second,1);
    assert(queries==2*GUARD && reads==1 && r.first==1 && r.second==UNI_CANCEL_READ_CANCELLED);
    assert(b[0]==44 && lseek(right,0,SEEK_CUR)==0);

#if WORKER
    for (int i=0; i<32; ++i) {
        reset(right);
        mode=IN_FLIGHT;
        a[0]=b[0]=0;
        r=probe_pair(&wake,NULL,first,second,1);
        assert(peer_returned && reads==2 && queries==2 && !probe_join(r));
        assert(r.first==1 && r.second==1 && a[0]=='a' && b[0]=='x');
        assert(lseek(left,0,SEEK_CUR)==1 && lseek(right,0,SEEK_CUR)==1);
    }
#endif
    reset(right);
    mode=NORMAL;
    int unreadable=open("left",O_WRONLY);
    assert(unreadable>=0);
    r=probe_pair(&wake,NULL,(probe_read){unreadable,a,1,0,0},second,1);
    assert(r.first==UNI_CANCEL_READ_FAILED && probe_join(r)==r.first && r.second==1 && b[0]=='x');
    reset(right);
    mode=AFTER_ERROR;
    r=probe_pair(&wake,NULL,(probe_read){unreadable,a,1,0,0},second,0);
    assert(r.first==UNI_CANCEL_READ_FAILED && r.second==UNI_CANCEL_READ_CANCELLED);
    assert(probe_join(r)==r.first && reads==1 && lseek(right,0,SEEK_CUR)==0);
    close(unreadable);
    test_positioned(right);

    /* Reusing the right descriptor for the left object must defeat the
       previous distinctness proof. Both reads now advance one cursor. */
    reset(right);
    mode=REUSED;
    assert(dup2(left,right)==right);
    r=probe_pair(&wake,NULL,first,second,1);
    assert(queries==2*GUARD && r.first==1 && r.second==1 && a[0]=='a' && b[0]=='b');
    assert(a[1]==43 && b[1]==45 && lseek(left,0,SEEK_CUR)==2);
    uni_cancel_read_close(&wake);
    r=probe_pair(&wake,NULL,first,second,1);
    assert(r.first==UNI_CANCEL_READ_FAILED && r.second==r.first);
    assert(queries==2*GUARD);
    assert(close(left)==0 && close(right)==0);
}
