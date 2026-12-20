/* Private POSIX host adapter for pure Crank C exports of the form
   fn(i32) -> E!i64. One owner, one outstanding batch, no borrowed inputs. */
#ifndef CRANK_NATIVE_TEAM_H
#define CRANK_NATIVE_TEAM_H
#include <pthread.h>
#include <stdint.h>
#include <stdlib.h>

enum { TEAM_WIDTH = 8, TEAM_CAPACITY = 64 };
typedef int32_t (*team_job)(int32_t, int64_t *);
typedef struct {
    int cancelled;
    int32_t error;
    int64_t value;
} team_result;
typedef struct {
    unsigned count;
    team_result slots[TEAM_CAPACITY];
} team_results;
typedef struct team {
    pthread_mutex_t lock;
    pthread_cond_t ready, done;
    pthread_t workers[TEAM_WIDTH - 1], owner;
    unsigned peers, stopping, depth;
    uint64_t generation;
    team_job job;
    int32_t inputs[TEAM_CAPACITY];
    unsigned next, remaining;
    team_results results;
} team;
typedef struct { team *scope; uint64_t generation; } team_ticket;

static _Thread_local unsigned team_depth;
/* Tickets belong to the owner thread. Reopening its storage must never
   resurrect a ticket from a previous scope on that thread. */
static _Thread_local uint64_t team_serial;

/* Internal synchronization errors leave no safe way to return stack storage
   to the owner. Fail closed even when assertions are compiled out. */
static void team_check(int code) {
    if (code) abort();
}

/* Claim in input order under the mutex. A claimed call owns its output
   until it publishes completion under the same mutex. */
static void team_run_one(team *t) {
    unsigned i = t->next++;
    team_result *out = &t->results.slots[i];
    team_check(pthread_mutex_unlock(&t->lock));
    ++team_depth;
    int64_t value = 0;
    out->error = t->job(t->inputs[i], &value);
    if (!out->error) out->value = value;
    --team_depth;
    team_check(pthread_mutex_lock(&t->lock));
    if (!--t->remaining) team_check(pthread_cond_signal(&t->done));
}

static void *team_worker(void *arg) {
    team *t = arg;
    team_check(pthread_mutex_lock(&t->lock));
    while (!t->stopping) {
        if (t->next < t->results.count) team_run_one(t);
        else team_check(pthread_cond_wait(&t->ready, &t->lock));
    }
    team_check(pthread_mutex_unlock(&t->lock));
    return NULL;
}

static void team_stop(team *t) {
    team_check(pthread_mutex_lock(&t->lock));
    t->stopping = 1;
    team_check(pthread_cond_broadcast(&t->ready));
    team_check(pthread_mutex_unlock(&t->lock));
    while (t->peers) team_check(pthread_join(t->workers[--t->peers], NULL));
}

/* The calling host owns 't' until close. On partial startup failure retire
   every peer before accepting work. Nested scopes always use their caller. */
static int team_open(team *t, unsigned width, team_job job) {
    if (!t || t->job || !width || width > TEAM_WIDTH || !job) return 0;
    *t = (team){.depth = team_depth, .owner = pthread_self(), .job = job};
    if (pthread_mutex_init(&t->lock, NULL)) { t->job = NULL; return 0; }
    if (pthread_cond_init(&t->ready, NULL)) goto release_lock;
    if (pthread_cond_init(&t->done, NULL)) goto release_ready;
    if (!team_depth) {
        while (t->peers + 1 < width) {
            if (pthread_create(&t->workers[t->peers], NULL, team_worker, t)) {
                team_stop(t);
                t->stopping = 0;
                break;
            }
            ++t->peers;
        }
    }
    return 1;
release_ready:
    team_check(pthread_cond_destroy(&t->ready));
release_lock:
    team_check(pthread_mutex_destroy(&t->lock));
    t->job = NULL;
    return 0;
}

/* Owner operations are never called from a submitted job on the same team.
   During caller fallback, the depth check rejects that re-entry too. */
static int team_owned(team *t) {
    return t && t->job && t->depth == team_depth && pthread_equal(pthread_self(), t->owner);
}

static int team_submit(team *t, const int32_t *inputs, unsigned n, team_ticket *ticket) {
    if (!team_owned(t) || !inputs || !ticket || !n || n > TEAM_CAPACITY ||
        t->results.count || team_serial == UINT64_MAX) return 0;
    team_check(pthread_mutex_lock(&t->lock));
    t->results = (team_results){.count = n};
    for (unsigned i = 0; i < n; ++i) t->inputs[i] = inputs[i];
    t->next = 0;
    t->remaining = n;
    t->generation = ++team_serial;
    *ticket = (team_ticket){t, t->generation};
    team_check(pthread_cond_broadcast(&t->ready));
    team_check(pthread_mutex_unlock(&t->lock));
    return 1;
}

static int team_matches(team *t, team_ticket ticket) {
    return team_owned(t) && t == ticket.scope && t->results.count &&
           t->generation == ticket.generation;
}

static int team_cancel(team *t, team_ticket ticket) {
    if (!team_matches(t, ticket)) return 0;
    team_check(pthread_mutex_lock(&t->lock));
    while (t->next < t->results.count) {
        t->results.slots[t->next++].cancelled = 1;
        --t->remaining;
    }
    team_check(pthread_mutex_unlock(&t->lock));
    return 1;
}

static int team_join(team *t, team_ticket ticket, team_results *out) {
    if (!out || !team_matches(t, ticket)) return 0;
    team_check(pthread_mutex_lock(&t->lock));
    while (t->next < t->results.count) team_run_one(t);
    while (t->remaining) team_check(pthread_cond_wait(&t->done, &t->lock));
    *out = t->results;
    t->results.count = 0;
    team_check(pthread_mutex_unlock(&t->lock));
    return 1;
}

static int team_close(team *t, team_results *out) {
    if (!team_owned(t) || !out) return 0;
    if (t->results.count) {
        if (!team_join(t, (team_ticket){t, t->generation}, out)) return 0;
    } else out->count = 0;
    team_stop(t);
    team_check(pthread_cond_destroy(&t->done));
    team_check(pthread_cond_destroy(&t->ready));
    team_check(pthread_mutex_destroy(&t->lock));
    t->job = NULL;
    return 1;
}

/* The host enters here. Returning early from the body still joins all calls
   before any team storage is released. The final batch is delivered to out. */
typedef int (*team_body)(team *, void *);
static int team_scope(unsigned width, team_job job, team_body body, void *context,
                      int *body_status, team_results *out) {
    team t = {0};
    if (!body || !body_status || !out || !team_open(&t, width, job)) return 0;
    *body_status = body(&t, context);
    team_check(!team_close(&t, out));
    return 1;
}
#endif
