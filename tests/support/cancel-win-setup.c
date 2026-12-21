/* Inject stops at Win32 call boundaries without a scheduler or wall clock. */
#undef NDEBUG
#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#ifndef _WIN32
#define _WIN32 1
#endif

typedef int HANDLE, BOOL;
typedef uint32_t DWORD;
typedef struct { HANDLE hEvent; } OVERLAPPED;
enum { FALSE, TRUE, INVALID_HANDLE_VALUE = -1, FILE_TYPE_PIPE = 3,
       WAIT_OBJECT_0 = 0, WAIT_TIMEOUT = 258, ERROR_SUCCESS = 0,
       ERROR_BROKEN_PIPE, ERROR_IO_PENDING, ERROR_OPERATION_ABORTED };
#define INFINITE UINT32_MAX

enum { WAKE = 1, INPUT, EVENT };
static enum { LOOKUP, WAIT, PEEK, CREATE, READ } phase;
static int peeks, waits, created, closed, reads, drained;
static int cancelled, expire;
static uint64_t now;
static void stop(void) {
    if (expire) now = 5;
    else cancelled = 1;
}

static uint64_t GetTickCount64(void) { return now; }
#ifdef UNI_TASK_WIN_PIPE
static uint64_t uni_monotonic_ns(void) { return now * 1000000; }
#endif
static DWORD WaitForSingleObject(HANDLE wake, DWORD delay) {
    assert(wake == WAKE);
    if (delay) {
        assert(phase == WAIT && delay == 5 && !waits++);
        /* The stop happens as a timed wait returns to the caller. */
        stop();
        return WAIT_TIMEOUT;
    }
    return cancelled ? WAIT_OBJECT_0 : WAIT_TIMEOUT;
}
static void Sleep(DWORD delay) {
    (void)delay;
    assert(0); /* Every probe supplies a wake event. */
}
static DWORD GetFileType(HANDLE file) {
    assert(file == INPUT);
    if (phase == LOOKUP) stop();
    return FILE_TYPE_PIPE;
}
static BOOL PeekNamedPipe(HANDLE file, void *b, DWORD n, DWORD *r, DWORD *available, DWORD *left) {
    assert(file == INPUT && !b && !n && !r && !left);
    ++peeks;
    if (phase == PEEK) stop();
    *available = phase == WAIT ? 0 : 1;
    return TRUE;
}
static HANDLE CreateEventW(void *security, BOOL manual, BOOL initial, void *name) {
    assert(!security && manual && !initial && !name && !created++);
    if (phase == CREATE) stop();
    return EVENT;
}
static BOOL CloseHandle(HANDLE event) {
    assert(event == EVENT && created && !closed++);
    return TRUE;
}
static BOOL ReadFile(HANDLE file, uint8_t *into, DWORD capacity, DWORD *count, OVERLAPPED *op) {
    assert(file == INPUT && capacity && !reads++);
    assert(!op || (op->hEvent == EVENT && !closed));
    *into = 'x';
    *count = 1;
    if (phase == READ) stop();
    return TRUE;
}
static BOOL GetOverlappedResult(HANDLE file, OVERLAPPED *op, DWORD *count, BOOL wait) {
    assert(file == INPUT && op->hEvent == EVENT && !closed && *count == 1 && wait && !drained++);
    return TRUE;
}
/* This model has only immediate completions. No pending I/O may be cancelled. */
#define WaitForMultipleObjects(n, events, all, delay) ((void)(events), (void)(delay), assert(0), WAIT_TIMEOUT)
#define CancelIoEx(...) assert(0)
#define GetLastError() (assert(0), ERROR_SUCCESS)
#include "c_cancel_windows_overlapped.h"

int main(void) {
    for (expire = 0; expire <= 1; ++expire) {
        for (int async = 0; async <= 1; ++async) {
            for (phase = LOOKUP; phase <= READ; ++phase) {
                if (async ? (phase == WAIT || phase == PEEK) : phase == CREATE) continue;
                peeks = waits = created = closed = reads = drained = cancelled = now = 0;
                uint64_t deadline = 5;
#ifdef UNI_TASK_WIN_PIPE
                /* Generated synchronous readers use monotonic nanoseconds.
                   Leave a fractional millisecond to exercise rounding up. */
                if (async) continue;
                deadline = 4500000;
#endif
                uint8_t data[] = {42, 43};
                int result = async
                    ? uni_win_overlapped_read_until(WAKE, INPUT, data, 2, &deadline)
                    : uni_win_pipe_read_until(WAKE, INPUT, data, 2, &deadline);
                int progress = phase == READ;
                assert(result == (progress ? 1 : expire ? UNI_WIN_PIPE_DEADLINE : UNI_WIN_PIPE_CANCELLED));
                assert(data[0] == (progress ? 'x' : 42) && data[1] == 43);
                assert(reads == progress && drained == (async && progress));
                assert(peeks == (!async && phase != LOOKUP) && waits == (phase == WAIT));
                assert(created == (async && phase != LOOKUP) && closed == created);
            }
        }
    }
}
