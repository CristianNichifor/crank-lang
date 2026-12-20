#include <assert.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include "module.h"

static unsigned creates, fail_at;
static int start(pthread_t *thread, const pthread_attr_t *attr, void *(*fn)(void *), void *arg) {
    if (++creates == fail_at) return 1;
    return pthread_create(thread, attr, fn, arg);
}
#define pthread_create start
#include "team.h"
#undef pthread_create

static atomic_uint calls;
static team *parent;

static int32_t nested(int32_t value, int64_t *out) {
    team child = {0};
    team_ticket ticket;
    team_results results;
    assert(!team_close(parent, &results));
    assert(team_open(&child, TEAM_WIDTH, evaluate));
    assert(!child.peers);
    assert(team_submit(&child, &value, 1, &ticket));
    assert(team_close(&child, &results));
    assert(results.count == 1 && !results.slots[0].cancelled);
    ++calls;
    *out = results.slots[0].value;
    return results.slots[0].error;
}

static void repeated(unsigned width) {
    team t = {0}, other = {0};
    parent = &t;
    calls = creates = 0;
    assert(!team_open(&t, 0, evaluate));
    assert(!team_open(&t, TEAM_WIDTH + 1, evaluate));
    assert(!team_open(&t, width, NULL));
    assert(team_open(&t, width, nested));
    assert(!team_open(&t, 1, evaluate));
    assert(t.peers == (fail_at ? 0 : width - 1));
    assert(team_open(&other, 1, evaluate));
    team_ticket ticket = {0}, previous, foreign;
    team_results results;
    int32_t inputs[TEAM_CAPACITY] = {0};
    assert(team_submit(&other, inputs, 1, &foreign));
    assert(!team_submit(&t, inputs, 0, &ticket));
    assert(!team_submit(&t, inputs, TEAM_CAPACITY + 1, &ticket));
    for (int round = 0; round < 64; ++round) {
        for (int i = 0; i < TEAM_CAPACITY; ++i) inputs[i] = round + i - 2;
        previous = ticket;
        assert(team_submit(&t, inputs, TEAM_CAPACITY, &ticket));
        inputs[0] = 100000;
        assert(!team_submit(&t, inputs, 1, &ticket));
        assert(!team_join(&t, previous, &results));
        assert(!team_cancel(&t, previous));
        assert(!team_cancel(&t, foreign));
        assert(!team_join(&t, foreign, &results));
        assert(!team_join(&t, ticket, NULL));
        assert(!team_close(&t, NULL));
        if (round == 63) assert(team_close(&t, &results));
        else assert(team_join(&t, ticket, &results));
        assert(!team_join(&t, ticket, &results));
        assert(!team_cancel(&t, ticket));
        assert(results.count == TEAM_CAPACITY);
        for (int i = 0; i < TEAM_CAPACITY; ++i) {
            int v = round + i - 2;
            assert(!results.slots[i].cancelled);
            assert(results.slots[i].error == (v < 0 ? lib_JobError_Negative :
                                              v == 0 ? lib_JobError_Zero : 0));
            assert(results.slots[i].value == (v > 0 ? v * v : 0));
        }
    }
    assert(calls == 64 * TEAM_CAPACITY);
    assert(!team_close(&t, &results));
    assert(!team_submit(&t, inputs, 1, &ticket));
    assert(team_open(&t, 1, evaluate));
    previous = ticket;
    assert(team_submit(&t, inputs, 1, &ticket));
    assert(!team_join(&t, previous, &results));
    assert(team_join(&t, ticket, &results));
    assert(team_close(&t, &results) && !results.count);
    assert(team_cancel(&other, foreign));
    assert(team_close(&other, &results));
    assert(results.count == 1 && results.slots[0].cancelled);
}

/* Hold the only worker after claim. This handshake is independent of timing. */
static pthread_mutex_t gate = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t changed = PTHREAD_COND_INITIALIZER;
static int claimed, released;
static int32_t held(int32_t value, int64_t *out) {
    team_check(pthread_mutex_lock(&gate));
    assert(!claimed);
    claimed = 1;
    team_check(pthread_cond_signal(&changed));
    while (!released) team_check(pthread_cond_wait(&changed, &gate));
    team_check(pthread_mutex_unlock(&gate));
    return evaluate(value, out);
}

static void cancel_during_work(void) {
    team t = {0};
    team_results results;
    team_ticket ticket;
    int32_t inputs[TEAM_CAPACITY] = {11};
    assert(team_open(&t, 2, held) && t.peers == 1);
    team_check(pthread_mutex_lock(&gate));
    assert(team_submit(&t, inputs, TEAM_CAPACITY, &ticket));
    while (!claimed) team_check(pthread_cond_wait(&changed, &gate));
    assert(team_cancel(&t, ticket));
    assert(team_cancel(&t, ticket));
    released = 1;
    team_check(pthread_cond_signal(&changed));
    team_check(pthread_mutex_unlock(&gate));
    assert(team_close(&t, &results));
    assert(results.count == TEAM_CAPACITY);
    assert(results.slots[0].value == 121 && !results.slots[0].cancelled);
    for (unsigned i = 1; i < TEAM_CAPACITY; ++i) assert(results.slots[i].cancelled);
}

static int early_exit(team *t, void *context) {
    int32_t inputs[] = {2, -1, 0, *(int32_t *)context};
    team_ticket ticket;
    assert(team_submit(t, inputs, 4, &ticket));
    return -7;
}

int main(void) {
    int status;
    int32_t value = 5;
    team_results tail;
    assert(team_scope(4, evaluate, early_exit, &value, &status, &tail));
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
    puts("joined");
}
