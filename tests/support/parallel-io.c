/* Included in the CLI's module.c before worker startup. Only visits between
   begin_io and end_io count. The two ordinary reads after the joins check
   the cursor positions separately. */
#include <assert.h>
#include <errno.h>
#include <stdlib.h>
#include <stdio.h>
#include <sys/stat.h>

static int held[4], visits[4], active, last_started;
static unsigned ordered, queries;
static pthread_t caller;

static char mode(void) { return getenv("CRANK_IO_TEST")[0]; }

static int create_worker(pthread_t *thread, const pthread_attr_t *attr, void *(*run)(void *), void *arg) {
    if (mode()=='n') return EAGAIN;
    return pthread_create(thread,attr,run,arg);
}
#define pthread_create create_worker

static void begin_io(const int *files, unsigned count, int executor) {
    assert(count==4 && !active);
    assert(!!executor==(mode()!='r' && mode()!='w'));
    caller=pthread_self();
    for (unsigned i=0; i<count; ++i) held[i]=files[i];
    active=1;
}

static int identify(int file, struct stat *info) {
    assert(active && !uni_pool.started);
    assert(queries<4 && file==held[queries]);
    ++queries;
    if (mode()=='l' && queries==4) { errno=EIO; return -1; }
    return fstat(file,info);
}

static int denied(unsigned i) {
    return (mode()=='r' && i==1) || (mode()=='w' && i==3);
}

static int visit(int file, char operation) {
    if (!active) return 0;
    unsigned i=0;
    while (i<4 && held[i]!=file) ++i;
    assert(i<4 && !denied(i) && "wprw"[i]==operation);
    assert(!__atomic_fetch_add(&visits[i],1,__ATOMIC_RELAXED));
    if (mode()=='p' || mode()=='e') {
        assert(uni_running && uni_running->index==i);
        assert(!!pthread_equal(caller,pthread_self())==(i==0));
        /* One worker must reach the last call while the caller is still
           inside the first. In error mode the read therefore fails first. */
        if (!i) {
            while (!__atomic_load_n(&last_started,__ATOMIC_ACQUIRE)) UNI_POOL_YIELD();
        } else if (i==3) __atomic_store_n(&last_started,1,__ATOMIC_RELEASE);
    } else {
        assert(pthread_equal(caller,pthread_self()));
        if (denied(ordered)) ++ordered;
        assert(ordered==i);
        ++ordered;
    }
    return mode()=='e' && i<2;
}

static void end_io(void) {
    assert(active);
    assert(queries==(mode()=='a' ? 2 : mode()=='r' || mode()=='w' ? 0 : 4));
    for (unsigned i=0; i<4; ++i) assert(visits[i]==!denied(i));
    active=0;
    fputs("joined once\n",stderr);
}
