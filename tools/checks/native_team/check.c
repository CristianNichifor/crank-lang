#include <assert.h>
#include "host_threads.h"
#include <stdatomic.h>
#include <stdio.h>
#include "module.h"

static unsigned creates, fail_at;
/* Count owner wakes of one team's idle peers. Only the owner sets or signals
   the watched condition, and it sets it while that team has no worker. */
static unsigned wake_ones, wake_alls;
#ifdef _WIN32
static CONDITION_VARIABLE *watched;
static void wake_one(CONDITION_VARIABLE *condition) {
    if (condition == watched) ++wake_ones;
    WakeConditionVariable(condition);
}
static void wake_all(CONDITION_VARIABLE *condition) {
    if (condition == watched) ++wake_alls;
    WakeAllConditionVariable(condition);
}
#define WakeConditionVariable wake_one
#define WakeAllConditionVariable wake_all
static uintptr_t start(void *security, unsigned stack, unsigned (__stdcall *fn)(void *),
                       void *arg, unsigned flags, unsigned *id) {
    if (++creates == fail_at) return 0;
    return _beginthreadex(security, stack, fn, arg, flags, id);
}
#define _beginthreadex start
#else
static pthread_cond_t *watched;
static int wake_one(pthread_cond_t *condition) {
    if (condition == watched) ++wake_ones;
    return pthread_cond_signal(condition);
}
static int wake_all(pthread_cond_t *condition) {
    if (condition == watched) ++wake_alls;
    return pthread_cond_broadcast(condition);
}
#define pthread_cond_signal wake_one
#define pthread_cond_broadcast wake_all
static int start(pthread_t *thread, const pthread_attr_t *attr, void *(*fn)(void *), void *arg) {
    if (++creates == fail_at) return 1;
    return pthread_create(thread, attr, fn, arg);
}
#define pthread_create start
#endif
#define CRANK_TEAM_IMPLEMENTATION
#include "crank_team.h"
#ifdef _WIN32
#undef _beginthreadex
#undef WakeConditionVariable
#undef WakeAllConditionVariable
#else
#undef pthread_create
#undef pthread_cond_signal
#undef pthread_cond_broadcast
#endif

static atomic_uint calls;
static crank_team *parent;

static int32_t nested(int32_t value, int64_t *out) {
    crank_team child = {0};
    crank_team_ticket ticket;
    crank_team_results results;
    assert(!crank_team_shutdown(parent, &results));
    assert(crank_team_detail_open(&child, CRANK_TEAM_MAX_WIDTH, evaluate));
    assert(!child.peers);
    assert(crank_team_submit(&child, &value, 1, &ticket));
    assert(crank_team_shutdown(&child, &results));
    assert(results.count == 1 && !results.slots[0].cancelled);
    ++calls;
    *out = results.slots[0].value;
    return results.slots[0].error;
}

static void repeated(unsigned width) {
    crank_team t = {0}, other = {0};
    parent = &t;
    calls = creates = 0;
    assert(!crank_team_detail_open(&t, 0, evaluate));
    assert(!crank_team_detail_open(&t, CRANK_TEAM_MAX_WIDTH + 1, evaluate));
    assert(!crank_team_detail_open(&t, width, NULL));
    assert(crank_team_detail_open(&t, width, nested));
    assert(!crank_team_detail_open(&t, 1, evaluate));
    assert(t.peers == (fail_at ? 0 : width - 1));
    assert(crank_team_detail_open(&other, 1, evaluate));
    crank_team_ticket ticket = {0}, previous, foreign;
    crank_team_results results;
    int32_t inputs[CRANK_TEAM_CAPACITY] = {0};
    assert(crank_team_submit(&other, inputs, 1, &foreign));
    assert(!crank_team_submit(&t, inputs, 0, &ticket));
    assert(!crank_team_submit(&t, inputs, CRANK_TEAM_CAPACITY + 1, &ticket));
    for (int round = 0; round < 64; ++round) {
        for (int i = 0; i < CRANK_TEAM_CAPACITY; ++i) inputs[i] = round + i - 2;
        previous = ticket;
        assert(crank_team_submit(&t, inputs, CRANK_TEAM_CAPACITY, &ticket));
        inputs[0] = 100000;
        assert(!crank_team_submit(&t, inputs, 1, &ticket));
        assert(!crank_team_join(&t, previous, &results));
        assert(!crank_team_cancel(&t, previous));
        assert(!crank_team_cancel(&t, foreign));
        assert(!crank_team_join(&t, foreign, &results));
        assert(!crank_team_join(&t, ticket, NULL));
        assert(!crank_team_shutdown(&t, NULL));
        if (round == 63) assert(crank_team_shutdown(&t, &results));
        else assert(crank_team_join(&t, ticket, &results));
        assert(!crank_team_join(&t, ticket, &results));
        assert(!crank_team_cancel(&t, ticket));
        assert(results.count == CRANK_TEAM_CAPACITY);
        for (int i = 0; i < CRANK_TEAM_CAPACITY; ++i) {
            int v = round + i - 2;
            assert(!results.slots[i].cancelled);
            assert(results.slots[i].error == (v < 0 ? lib_JobError_Negative :
                                              v == 0 ? lib_JobError_Zero : 0));
            assert(results.slots[i].value == (v > 0 ? v * v : 0));
        }
    }
    assert(calls == 64 * CRANK_TEAM_CAPACITY);
    assert(!crank_team_shutdown(&t, &results));
    assert(!crank_team_submit(&t, inputs, 1, &ticket));
    assert(crank_team_detail_open(&t, 1, evaluate));
    previous = ticket;
    assert(crank_team_submit(&t, inputs, 1, &ticket));
    assert(!crank_team_join(&t, previous, &results));
    assert(crank_team_join(&t, ticket, &results));
    assert(crank_team_shutdown(&t, &results) && !results.count);
    assert(crank_team_cancel(&other, foreign));
    assert(crank_team_shutdown(&other, &results));
    assert(results.count == 1 && results.slots[0].cancelled);
}

/* Hold the only worker after claim. This handshake is independent of timing. */
static crank_team gate;
static int claimed, released;
static int32_t held(int32_t value, int64_t *out) {
    crank_team_detail_lock(&gate);
    assert(!claimed);
    claimed = 1;
    crank_team_detail_complete(&gate);
    while (!released) crank_team_detail_wait(&gate, &gate.done);
    crank_team_detail_unlock(&gate);
    return evaluate(value, out);
}

static void cancel_during_work(void) {
    crank_team t = {0};
    crank_team_results results;
    crank_team_ticket ticket;
    int32_t inputs[CRANK_TEAM_CAPACITY] = {11};
    assert(crank_team_detail_open(&gate, 1, evaluate));
    assert(crank_team_detail_open(&t, 2, held) && t.peers == 1);
    crank_team_detail_lock(&gate);
    assert(crank_team_submit(&t, inputs, CRANK_TEAM_CAPACITY, &ticket));
    while (!claimed) crank_team_detail_wait(&gate, &gate.done);
    assert(crank_team_cancel(&t, ticket));
    assert(crank_team_cancel(&t, ticket));
    released = 1;
    crank_team_detail_complete(&gate);
    crank_team_detail_unlock(&gate);
    assert(crank_team_shutdown(&t, &results));
    assert(crank_team_shutdown(&gate, &gate.results));
    assert(results.count == CRANK_TEAM_CAPACITY);
    assert(results.slots[0].value == 121 && !results.slots[0].cancelled);
    for (unsigned i = 1; i < CRANK_TEAM_CAPACITY; ++i) assert(results.slots[i].cancelled);
}

/* Each job waits until enough jobs of its batch are claimed, so that many
   distinct peers must run without the owner. */
static unsigned arrived, expected;
static int32_t crowd(int32_t value, int64_t *out) {
    crank_team_detail_lock(&gate);
    ++arrived;
    crank_team_detail_notify(&gate);
    while (arrived < expected) crank_team_detail_wait(&gate, &gate.ready);
    crank_team_detail_unlock(&gate);
    return evaluate(value, out);
}

/* A one-job batch wakes one peer and larger batches wake every peer. Either
   way the peers start the jobs before join. A serial team wakes nobody.
   Results keep input order. */
static void small_batches(void) {
    crank_team t = {0}, serial = {0};
    crank_team_results results;
    crank_team_ticket ticket;
    int32_t inputs[CRANK_TEAM_CAPACITY];
    for (int i = 0; i < CRANK_TEAM_CAPACITY; ++i) inputs[i] = i + 1;
    watched = &t.ready;
    assert(crank_team_detail_open(&gate, 1, evaluate));
    assert(crank_team_detail_open(&t, CRANK_TEAM_MAX_WIDTH, crowd));
    assert(t.peers == CRANK_TEAM_MAX_WIDTH - 1);
    for (unsigned n = 1; n <= CRANK_TEAM_MAX_WIDTH + 1; ++n) {
        crank_team_detail_lock(&gate);
        arrived = wake_ones = wake_alls = 0;
        expected = n < t.peers ? n : t.peers;
        assert(crank_team_submit(&t, inputs, n, &ticket));
        assert(wake_ones == (n == 1) && wake_alls == (n > 1));
        while (arrived < expected) crank_team_detail_wait(&gate, &gate.ready);
        crank_team_detail_unlock(&gate);
        assert(crank_team_join(&t, ticket, &results));
        assert(results.count == n && arrived == n);
        for (unsigned i = 0; i < n; ++i) {
            assert(!results.slots[i].cancelled && !results.slots[i].error);
            assert(results.slots[i].value == (int64_t)(i + 1) * (i + 1));
        }
    }
    assert(crank_team_shutdown(&t, &results) && !results.count);
    assert(crank_team_shutdown(&gate, &results));
    watched = &serial.ready;
    assert(crank_team_detail_open(&serial, 1, evaluate) && !serial.peers);
    for (unsigned n = 1; n <= 2; ++n) {
        wake_ones = wake_alls = 0;
        assert(crank_team_submit(&serial, inputs, n, &ticket));
        assert(!wake_ones && !wake_alls);
        assert(crank_team_join(&serial, ticket, &results));
        assert(results.count == n && results.slots[n - 1].value == (int64_t)n * n);
    }
    assert(crank_team_shutdown(&serial, &results) && !results.count);
    watched = NULL;
}

static int early_exit(crank_team *t, void *context) {
    int32_t inputs[] = {2, -1, 0, *(int32_t *)context};
    crank_team_ticket ticket;
    assert(crank_team_submit(t, inputs, 4, &ticket));
    return -7;
}

static void *wrong_owner(void *context) {
    crank_team *t = context;
    crank_team_ticket unused;
    crank_team_results results;
    int32_t x = 1;
    assert(!crank_team_width(t));
    assert(!crank_team_submit(t, &x, 1, &unused));
    assert(!crank_team_shutdown(t, &results));
    return NULL;
}

static int serial_body(crank_team *t, void *context) {
    crank_team *outer = context;
    assert(crank_team_width(t) == 1 && !crank_team_width(outer));
    int32_t x = 7;
    crank_team_ticket ticket;
    assert(crank_team_submit(t, &x, 1, &ticket));
    assert(crank_team_cancel(t, ticket));
    return 3;
}

static int finish(crank_team *t, void *context) {
    assert(crank_team_width(t) == *(unsigned *)context);
    host_thread thief;
    host_start(&thief, wrong_owner, t);
    host_join(thief);
    crank_team_results results;
    int status;
    assert(crank_team_scope(8, evaluate, serial_body, t, &status, &results));
    assert(status == 3 && results.count == 1 && results.slots[0].cancelled);
    int32_t x = 12;
    crank_team_ticket ticket;
    assert(crank_team_submit(t, &x, 1, &ticket));
    assert(crank_team_shutdown(t, &results));
    assert(results.count == 1 && results.slots[0].value == 144);
    assert(!crank_team_width(t));
    assert(!crank_team_shutdown(t, &results));
    assert(!crank_team_join(t, ticket, &results));
    assert(!crank_team_cancel(t, ticket));
    assert(!crank_team_submit(t, &x, 1, &ticket));
    return 5;
}

/* Both threads make their first submission. Thread-local counters alone
   would let the second owner consume the first owner's expired ticket. */
static int first_submission(crank_team *t, void *context) {
    crank_team_ticket *old = context, current;
    crank_team_results results;
    int32_t x = 9;
    assert(crank_team_submit(t, &x, 1, &current));
    assert(!crank_team_cancel(t, *old));
    assert(!crank_team_join(t, *old, &results));
    *old = current;
    return 17;
}

static void *new_owner(void *context) {
    crank_team_results results;
    int status;
    assert(crank_team_scope(1, evaluate, first_submission, context, &status, &results));
    assert(status == 17 && results.count == 1 && results.slots[0].value == 81);
    return NULL;
}

static int exhausted(crank_team *t, void *context) {
    crank_team_ticket ticket = {0};
    assert(!crank_team_submit(t, context, 1, &ticket));
    assert(!ticket.generation);
    return 6;
}

int main(void) {
    int status;
    int32_t value = 5;
    crank_team_results tail;
    assert(crank_team_scope(4, evaluate, early_exit, &value, &status, &tail));
    assert(status == -7 && tail.count == 4);
    assert(tail.slots[0].value == 4 && tail.slots[3].value == 25);
    assert(tail.slots[1].error == lib_JobError_Negative && tail.slots[2].error == lib_JobError_Zero);
    repeated(1);
    repeated(2);
    repeated(8);
    fail_at = 1;
    repeated(8);
    fail_at = 3;
    repeated(8);
    fail_at = 0;
    cancel_during_work();
    small_batches();
    unsigned width = 4;
    assert(crank_team_scope(4, evaluate, finish, &width, &status, &tail));
    assert(status == 5 && !tail.count);
    creates = 0;
    fail_at = 2;
    width = 1;
    assert(crank_team_scope(4, evaluate, finish, &width, &status, &tail));
    assert(status == 5 && !tail.count);
    crank_team_ticket old = {0};
    for (int i = 0; i < 2; ++i) {
        host_thread owner;
        host_start(&owner, new_owner, &old);
        host_join(owner);
    }
    crank_team_detail_serial = UINT64_MAX;
    assert(crank_team_scope(1, evaluate, exhausted, &value, &status, &tail));
    assert(status == 6 && !tail.count);
    puts("joined");
}
