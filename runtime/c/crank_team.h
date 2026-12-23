/* Opt-in C11 host adapter for pure Crank C exports of the form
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
#ifdef _WIN32
#include <windows.h>
#include <process.h>
#else
#include <pthread.h>
#endif
#include <stdatomic.h>
#include <stdlib.h>

struct crank_team {
#ifdef _WIN32
    SRWLOCK lock;
    CONDITION_VARIABLE ready, done;
    HANDLE workers[CRANK_TEAM_MAX_WIDTH - 1];
    DWORD owner;
#else
    pthread_mutex_t lock;
    pthread_cond_t ready, done;
    pthread_t workers[CRANK_TEAM_MAX_WIDTH - 1], owner;
#endif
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

#ifdef _WIN32
static void crank_team_detail_lock(crank_team *t) { AcquireSRWLockExclusive(&t->lock); }
static void crank_team_detail_unlock(crank_team *t) { ReleaseSRWLockExclusive(&t->lock); }
static void crank_team_detail_notify(crank_team *t) { WakeAllConditionVariable(&t->ready); }
static void crank_team_detail_wake(crank_team *t) { WakeConditionVariable(&t->ready); }
static void crank_team_detail_complete(crank_team *t) { WakeConditionVariable(&t->done); }
static void crank_team_detail_wait(crank_team *t, CONDITION_VARIABLE *condition) {
    crank_team_detail_check(!SleepConditionVariableSRW(condition, &t->lock, INFINITE, 0));
}
#else
static void crank_team_detail_lock(crank_team *t) {
    crank_team_detail_check(pthread_mutex_lock(&t->lock));
}
static void crank_team_detail_unlock(crank_team *t) {
    crank_team_detail_check(pthread_mutex_unlock(&t->lock));
}
static void crank_team_detail_notify(crank_team *t) {
    crank_team_detail_check(pthread_cond_broadcast(&t->ready));
}
static void crank_team_detail_wake(crank_team *t) {
    crank_team_detail_check(pthread_cond_signal(&t->ready));
}
static void crank_team_detail_complete(crank_team *t) {
    crank_team_detail_check(pthread_cond_signal(&t->done));
}
static void crank_team_detail_wait(crank_team *t, pthread_cond_t *condition) {
    crank_team_detail_check(pthread_cond_wait(condition, &t->lock));
}
#endif

/* Offer a published batch while holding the mutex. One job wakes one idle
   peer and a larger batch wakes them all. A serial team has nobody to wake.
   A peer that is not yet waiting checks for work under the mutex first.
   Join never depends on a wake. */
static void crank_team_detail_offer(crank_team *t, unsigned n) {
    if (!t->peers) return;
    if (n == 1) crank_team_detail_wake(t);
    else crank_team_detail_notify(t);
}

/* Claim in input order under the mutex. A claimed call owns its output
   until it publishes completion under the same mutex. */
static void crank_team_detail_run_one(crank_team *t) {
    unsigned i = t->next++;
    crank_team_result *out = &t->results.slots[i];
    crank_team_detail_unlock(t);
    ++crank_team_detail_depth;
    int64_t value = 0;
    out->error = t->job(t->inputs[i], &value);
    if (!out->error) out->value = value;
    --crank_team_detail_depth;
    crank_team_detail_lock(t);
    if (!--t->remaining) crank_team_detail_complete(t);
}

#ifdef _WIN32
static unsigned __stdcall crank_team_detail_worker(void *arg) {
#else
static void *crank_team_detail_worker(void *arg) {
#endif
    crank_team *t = arg;
    crank_team_detail_lock(t);
    while (!t->stopping) {
        if (t->next < t->results.count) crank_team_detail_run_one(t);
        else crank_team_detail_wait(t, &t->ready);
    }
    crank_team_detail_unlock(t);
    return 0;
}

static void crank_team_detail_stop(crank_team *t) {
    crank_team_detail_lock(t);
    t->stopping = 1;
    crank_team_detail_notify(t);
    crank_team_detail_unlock(t);
    while (t->peers) {
#ifdef _WIN32
        HANDLE thread = t->workers[--t->peers];
        crank_team_detail_check(WaitForSingleObject(thread, INFINITE) != WAIT_OBJECT_0);
        crank_team_detail_check(!CloseHandle(thread));
#else
        crank_team_detail_check(pthread_join(t->workers[--t->peers], NULL));
#endif
    }
}

/* The calling host owns 't' until close. On partial startup failure retire
   every peer before accepting work. Nested scopes always use their caller. */
static int crank_team_detail_open(crank_team *t, unsigned width, crank_team_job job) {
    if (!t || t->job || !width || width > CRANK_TEAM_MAX_WIDTH || !job) return 0;
#ifdef _WIN32
    *t = (crank_team){.depth = crank_team_detail_depth, .owner = GetCurrentThreadId(), .job = job};
    InitializeSRWLock(&t->lock);
    InitializeConditionVariable(&t->ready);
    InitializeConditionVariable(&t->done);
#else
    *t = (crank_team){.depth = crank_team_detail_depth, .owner = pthread_self(), .job = job};
    if (pthread_mutex_init(&t->lock, NULL)) { t->job = NULL; return 0; }
    if (pthread_cond_init(&t->ready, NULL)) goto release_lock;
    if (pthread_cond_init(&t->done, NULL)) goto release_ready;
#endif
    if (!crank_team_detail_depth) {
        while (t->peers + 1 < width) {
#ifdef _WIN32
            /* The CRT owns thread-local setup. Reserve 8 MiB like the native task pool. */
            HANDLE thread = (HANDLE)_beginthreadex(NULL, 8u << 20, crank_team_detail_worker, t,
                                                    STACK_SIZE_PARAM_IS_A_RESERVATION, NULL);
            t->workers[t->peers] = thread;
            if (!thread) {
#else
            if (pthread_create(&t->workers[t->peers], NULL, crank_team_detail_worker, t)) {
#endif
                crank_team_detail_stop(t);
                t->stopping = 0;
                break;
            }
            ++t->peers;
        }
    }
    return 1;
#ifndef _WIN32
release_ready:
    crank_team_detail_check(pthread_cond_destroy(&t->ready));
release_lock:
    crank_team_detail_check(pthread_mutex_destroy(&t->lock));
    t->job = NULL;
    return 0;
#endif
}

/* Owner operations are never called from a submitted job on the same team.
   During caller fallback, the depth check rejects that re-entry too. */
static int crank_team_detail_owned(crank_team *t) {
    if (!t || !t->job || t->depth != crank_team_detail_depth) return 0;
#ifdef _WIN32
    return GetCurrentThreadId() == t->owner;
#else
    return pthread_equal(pthread_self(), t->owner);
#endif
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
    crank_team_detail_lock(t);
    t->results = (crank_team_results){.count = n};
    for (unsigned i = 0; i < n; ++i) t->inputs[i] = inputs[i];
    t->next = 0;
    t->remaining = n;
    t->generation = generation;
    *ticket = (crank_team_ticket){t->generation};
    crank_team_detail_offer(t, n);
    crank_team_detail_unlock(t);
    return 1;
}

static int crank_team_detail_matches(crank_team *t, crank_team_ticket ticket) {
    return crank_team_detail_owned(t) && t->results.count &&
           t->generation == ticket.generation;
}

/* Only unclaimed inputs are cancelled. Join still returns every slot. */
int crank_team_cancel(crank_team *t, crank_team_ticket ticket) {
    if (!crank_team_detail_matches(t, ticket)) return 0;
    crank_team_detail_lock(t);
    while (t->next < t->results.count) {
        t->results.slots[t->next++].cancelled = 1;
        --t->remaining;
    }
    crank_team_detail_unlock(t);
    return 1;
}

/* Complete pending work, copy ordered results, and consume the ticket. */
int crank_team_join(crank_team *t, crank_team_ticket ticket, crank_team_results *out) {
    if (!out || !crank_team_detail_matches(t, ticket)) return 0;
    crank_team_detail_lock(t);
    while (t->next < t->results.count) crank_team_detail_run_one(t);
    while (t->remaining) crank_team_detail_wait(t, &t->done);
    *out = t->results;
    t->results.count = 0;
    crank_team_detail_unlock(t);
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
#ifndef _WIN32
    crank_team_detail_check(pthread_cond_destroy(&t->done));
    crank_team_detail_check(pthread_cond_destroy(&t->ready));
    crank_team_detail_check(pthread_mutex_destroy(&t->lock));
#endif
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
