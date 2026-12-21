/* Compile against the Windows SDK or the pthread-backed test model. */
#undef NDEBUG
#include <assert.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include "module.h"
#include <windows.h>
#include <process.h>

static unsigned attempts, fail_at, waits, closes;
static uintptr_t start(void *security, unsigned stack, unsigned (__stdcall *fn)(void *),
                       void *arg, unsigned flags, unsigned *id) {
    assert(!security && !id && stack == (8u << 20));
    assert(flags == STACK_SIZE_PARAM_IS_A_RESERVATION);
    if (++attempts == fail_at) return 0;
    return _beginthreadex(security, stack, fn, arg, flags, id);
}
static DWORD wait_worker(HANDLE thread, DWORD timeout) {
    assert(timeout == INFINITE);
    ++waits;
    return WaitForSingleObject(thread, timeout);
}
static int close_worker(HANDLE thread) {
    assert(waits == closes + 1);
    ++closes;
    return CloseHandle(thread);
}

#define _beginthreadex start
#define WaitForSingleObject wait_worker
#define CloseHandle close_worker
#define CRANK_TEAM_IMPLEMENTATION
#include "crank_team.h"
#undef CloseHandle
#undef WaitForSingleObject
#undef _beginthreadex

static atomic_uint claimed, released;
static crank_team *parent;
static int child(crank_team *team, void *arg) {
    crank_team_ticket ticket;
    assert(crank_team_width(team) == 1);
    assert(crank_team_submit(team, arg, 1, &ticket));
    return 17;
}

static int32_t held(int32_t value, int64_t *out) {
    crank_team_results results;
    int status;
    assert(!crank_team_shutdown(parent, &results));
    assert(crank_team_scope(4, evaluate, child, &value, &status, &results));
    assert(status == 17 && results.count == 1);
    ++claimed;
    while (!released) Sleep(1);
    *out = results.slots[0].value;
    return results.slots[0].error;
}

static int batch(crank_team *team, void *arg) {
    unsigned width = *(unsigned *)arg;
    assert(crank_team_width(team) == width);
    int32_t inputs[CRANK_TEAM_CAPACITY] = {5, -1, 0, 3};
    crank_team_ticket ticket, next;
    crank_team_results results;
    parent = team;
    assert(crank_team_submit(team, inputs, CRANK_TEAM_CAPACITY, &ticket));
    assert(!crank_team_submit(team, inputs, 1, &next));
    while (claimed < width - 1) Sleep(1);
    assert(crank_team_cancel(team, ticket));
    released = 1;
    assert(crank_team_join(team, ticket, &results));
    assert(!crank_team_join(team, ticket, &results));
    assert(results.count == CRANK_TEAM_CAPACITY);
    for (unsigned i = 0; i < results.count; ++i)
        assert(results.slots[i].cancelled == (i >= width - 1));
    if (width > 1) {
        assert(results.slots[0].value == 25);
        assert(results.slots[1].error == lib_JobError_Negative);
        assert(results.slots[2].error == lib_JobError_Zero);
    }
    assert(crank_team_submit(team, inputs, 4, &next));
    assert(!crank_team_cancel(team, ticket));
    inputs[3] = 100;
    return -1;
}

int main(void) {
#ifdef CRANK_REQUIRE_WINDOWS_ARM64
#if !defined(_M_ARM64) || defined(_M_ARM64EC)
#error The Windows ARM64 probe requires a native ARM64 executable
#endif
    SYSTEM_INFO host;
    GetNativeSystemInfo(&host);
    assert(host.wProcessorArchitecture == PROCESSOR_ARCHITECTURE_ARM64);
#endif
    for (fail_at = 0; fail_at < CRANK_TEAM_MAX_WIDTH; ++fail_at) {
        attempts = waits = closes = 0;
        claimed = released = 0;
        unsigned width = fail_at ? 1 : CRANK_TEAM_MAX_WIDTH;
        crank_team_results tail;
        int status;
        assert(crank_team_scope(CRANK_TEAM_MAX_WIDTH, held, batch, &width, &status, &tail));
        assert(status == -1 && tail.count == 4 && tail.slots[3].value == 9);
        assert(claimed == width - 1 + 4);
        assert(attempts == (fail_at ? fail_at : CRANK_TEAM_MAX_WIDTH - 1));
        assert(closes == waits && closes == attempts - !!fail_at);
    }
    puts("joined");
    return 0;
}
