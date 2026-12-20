/* Opt-in C11 POSIX host adapter for pure Crank C exports of the form
   fn(i32) -> E!i64. One owner, one outstanding batch, no borrowed inputs. */
#ifndef CRANK_TEAM_H
#define CRANK_TEAM_H
#include <stdint.h>

enum { CRANK_TEAM_MAX_WIDTH = 8, CRANK_TEAM_CAPACITY = 64 };
typedef int32_t (*crank_team_job)(int32_t, int64_t *);
typedef struct {
    int cancelled;
    int32_t error;
    int64_t value;
} crank_team_result;
typedef struct {
    unsigned count;
    crank_team_result slots[CRANK_TEAM_CAPACITY];
} crank_team_results;
typedef struct crank_team crank_team;
typedef int (*crank_team_body)(crank_team *, void *);
typedef struct { uint64_t generation; } crank_team_ticket;

/* Define CRANK_TEAM_IMPLEMENTATION in exactly one C translation unit.
   Each operation returns one on success, zero on refusal, except width.
   The scope owns the opaque team for the dynamic extent of its body. */
int crank_team_scope(unsigned width, crank_team_job job, crank_team_body body,
                     void *context, int *body_status, crank_team_results *tail);
unsigned crank_team_width(crank_team *t);
int crank_team_submit(crank_team *t, const int32_t *inputs, unsigned n, crank_team_ticket *ticket);
int crank_team_cancel(crank_team *t, crank_team_ticket ticket);
int crank_team_join(crank_team *t, crank_team_ticket ticket, crank_team_results *out);
int crank_team_shutdown(crank_team *t, crank_team_results *out);

#ifdef CRANK_TEAM_IMPLEMENTATION
#include <pthread.h>
#include <stdatomic.h>
#include <stdlib.h>

struct crank_team {
    pthread_mutex_t lock;
    pthread_cond_t ready, done;
    pthread_t workers[CRANK_TEAM_MAX_WIDTH - 1], owner;
    unsigned peers, stopping, depth;
    uint64_t generation;
    crank_team_job job;
    int32_t inputs[CRANK_TEAM_CAPACITY];
    unsigned next, remaining;
    crank_team_results results;
};

static _Thread_local unsigned crank_team_detail_depth;
/* A single non-wrapping counter rejects consumed tickets even when a
   host reuses stack storage or a ticket comes from a different thread.
   Batch publication itself uses the scope lock. */
static _Atomic uint64_t crank_team_detail_serial;

static uint64_t crank_team_detail_reserve(void) {
    uint64_t old = atomic_load_explicit(&crank_team_detail_serial, memory_order_relaxed);
    while (old != UINT64_MAX) {
        if (atomic_compare_exchange_weak_explicit(&crank_team_detail_serial, &old, old + 1,
                                                  memory_order_relaxed, memory_order_relaxed))
            return old + 1;
    }
    return 0;
}

/* Internal synchronization errors leave no safe way to return stack storage
   to the owner. Fail closed even when assertions are compiled out. */
static void crank_team_detail_check(int code) {
    if (code) abort();
}

/* Claim in input order under the mutex. A claimed call owns its output
   until it publishes completion under the same mutex. */
static void crank_team_detail_run_one(crank_team *t) {
    unsigned i = t->next++;
    crank_team_result *out = &t->results.slots[i];
    crank_team_detail_check(pthread_mutex_unlock(&t->lock));
    ++crank_team_detail_depth;
    int64_t value = 0;
    out->error = t->job(t->inputs[i], &value);
    if (!out->error) out->value = value;
    --crank_team_detail_depth;
    crank_team_detail_check(pthread_mutex_lock(&t->lock));
    if (!--t->remaining) crank_team_detail_check(pthread_cond_signal(&t->done));
}

static void *crank_team_detail_worker(void *arg) {
    crank_team *t = arg;
    crank_team_detail_check(pthread_mutex_lock(&t->lock));
    while (!t->stopping) {
        if (t->next < t->results.count) crank_team_detail_run_one(t);
        else crank_team_detail_check(pthread_cond_wait(&t->ready, &t->lock));
    }
    crank_team_detail_check(pthread_mutex_unlock(&t->lock));
    return NULL;
}

static void crank_team_detail_stop(crank_team *t) {
    crank_team_detail_check(pthread_mutex_lock(&t->lock));
    t->stopping = 1;
    crank_team_detail_check(pthread_cond_broadcast(&t->ready));
    crank_team_detail_check(pthread_mutex_unlock(&t->lock));
    while (t->peers) crank_team_detail_check(pthread_join(t->workers[--t->peers], NULL));
}

/* The calling host owns 't' until close. On partial startup failure retire
   every peer before accepting work. Nested scopes always use their caller. */
static int crank_team_detail_open(crank_team *t, unsigned width, crank_team_job job) {
    if (!t || t->job || !width || width > CRANK_TEAM_MAX_WIDTH || !job) return 0;
    *t = (crank_team){.depth = crank_team_detail_depth, .owner = pthread_self(), .job = job};
    if (pthread_mutex_init(&t->lock, NULL)) { t->job = NULL; return 0; }
    if (pthread_cond_init(&t->ready, NULL)) goto release_lock;
    if (pthread_cond_init(&t->done, NULL)) goto release_ready;
    if (!crank_team_detail_depth) {
        while (t->peers + 1 < width) {
            if (pthread_create(&t->workers[t->peers], NULL, crank_team_detail_worker, t)) {
                crank_team_detail_stop(t);
                t->stopping = 0;
                break;
            }
            ++t->peers;
        }
    }
    return 1;
release_ready:
    crank_team_detail_check(pthread_cond_destroy(&t->ready));
release_lock:
    crank_team_detail_check(pthread_mutex_destroy(&t->lock));
    t->job = NULL;
    return 0;
}

/* Owner operations are never called from a submitted job on the same team.
   During caller fallback, the depth check rejects that re-entry too. */
static int crank_team_detail_owned(crank_team *t) {
    return t && t->job && t->depth == crank_team_detail_depth && pthread_equal(pthread_self(), t->owner);
}

/* The actual width includes the caller. A serial fallback reports one. */
unsigned crank_team_width(crank_team *t) {
    return crank_team_detail_owned(t) ? t->peers + 1 : 0;
}

/* Copy a single batch into the scope. Refusal leaves ticket untouched. */
int crank_team_submit(crank_team *t, const int32_t *inputs, unsigned n, crank_team_ticket *ticket) {
    if (!crank_team_detail_owned(t) || !inputs || !ticket || !n || n > CRANK_TEAM_CAPACITY ||
        t->results.count) return 0;
    uint64_t generation = crank_team_detail_reserve();
    if (!generation) return 0;
    crank_team_detail_check(pthread_mutex_lock(&t->lock));
    t->results = (crank_team_results){.count = n};
    for (unsigned i = 0; i < n; ++i) t->inputs[i] = inputs[i];
    t->next = 0;
    t->remaining = n;
    t->generation = generation;
    *ticket = (crank_team_ticket){t->generation};
    crank_team_detail_check(pthread_cond_broadcast(&t->ready));
    crank_team_detail_check(pthread_mutex_unlock(&t->lock));
    return 1;
}

static int crank_team_detail_matches(crank_team *t, crank_team_ticket ticket) {
    return crank_team_detail_owned(t) && t->results.count &&
           t->generation == ticket.generation;
}

/* Only unclaimed inputs are cancelled. Join still returns every slot. */
int crank_team_cancel(crank_team *t, crank_team_ticket ticket) {
    if (!crank_team_detail_matches(t, ticket)) return 0;
    crank_team_detail_check(pthread_mutex_lock(&t->lock));
    while (t->next < t->results.count) {
        t->results.slots[t->next++].cancelled = 1;
        --t->remaining;
    }
    crank_team_detail_check(pthread_mutex_unlock(&t->lock));
    return 1;
}

/* Complete pending work, copy ordered results, and consume the ticket. */
int crank_team_join(crank_team *t, crank_team_ticket ticket, crank_team_results *out) {
    if (!out || !crank_team_detail_matches(t, ticket)) return 0;
    crank_team_detail_check(pthread_mutex_lock(&t->lock));
    while (t->next < t->results.count) crank_team_detail_run_one(t);
    while (t->remaining) crank_team_detail_check(pthread_cond_wait(&t->done, &t->lock));
    *out = t->results;
    t->results.count = 0;
    crank_team_detail_check(pthread_mutex_unlock(&t->lock));
    return 1;
}

/* Drain any outstanding batch and release all workers before returning.
   After explicit shutdown, the enclosing scope delivers an empty tail. */
int crank_team_shutdown(crank_team *t, crank_team_results *out) {
    if (!crank_team_detail_owned(t) || !out) return 0;
    if (t->results.count) {
        if (!crank_team_join(t, (crank_team_ticket){t->generation}, out)) return 0;
    } else out->count = 0;
    crank_team_detail_stop(t);
    crank_team_detail_check(pthread_cond_destroy(&t->done));
    crank_team_detail_check(pthread_cond_destroy(&t->ready));
    crank_team_detail_check(pthread_mutex_destroy(&t->lock));
    t->job = NULL;
    return 1;
}

/* The host enters here. Returning early from the body still joins all calls
   before any team storage is released. The final batch is delivered to out. */
int crank_team_scope(unsigned width, crank_team_job job, crank_team_body body,
                     void *context, int *body_status, crank_team_results *out) {
    crank_team t = {0};
    if (!body || !body_status || !out || !crank_team_detail_open(&t, width, job)) return 0;
    /* Nested scopes in the body and in jobs both use serial fallback. */
    t.depth = ++crank_team_detail_depth;
    *body_status = body(&t, context);
    if (t.job) crank_team_detail_check(!crank_team_shutdown(&t, out));
    else out->count = 0;
    --crank_team_detail_depth;
    return 1;
}
#endif /* CRANK_TEAM_IMPLEMENTATION */
#endif /* CRANK_TEAM_H */
