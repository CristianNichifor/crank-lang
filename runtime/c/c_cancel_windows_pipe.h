/* Private Win32 prototype for synchronous CreatePipe read handles. The host
   keeps the handle open and exclusively owns its read side (including any
   duplicates) until return. No other synchronous calls may share this end.
   A manual-reset event belongs to the cancellation scope and stays signalled
   through reader teardown. Both handles are borrowed.

   CreatePipe does not provide overlapped I/O. Wait on cancellation and check
   for data every 8 ms, so the caller never issues an empty blocking read.
   This does not cover sockets, message pipes, consoles or regular files. */
#if defined(_WIN32) && !defined(UNI_CANCEL_WINDOWS_PIPE_H)
#define UNI_CANCEL_WINDOWS_PIPE_H
#include <windows.h>
#include <stdint.h>

enum { UNI_WIN_PIPE_FAILED = -1, UNI_WIN_PIPE_CANCELLED = -2, UNI_WIN_PIPE_DEADLINE = -3 };

/* Absolute GetTickCount64 milliseconds in standalone probes. Generated
   tasks use the same performance-counter nanoseconds as time.monotonic. */
static inline int uni_win_pipe_check(HANDLE wake, const uint64_t *deadline, DWORD *delay) {
    if (!wake && !deadline) return UNI_WIN_PIPE_FAILED;
    DWORD ready = wake ? WaitForSingleObject(wake, 0) : WAIT_TIMEOUT;
    if (ready == WAIT_OBJECT_0) return UNI_WIN_PIPE_CANCELLED;
    if (ready != WAIT_TIMEOUT) return UNI_WIN_PIPE_FAILED;
    *delay = 8;
    if (deadline) {
#ifdef UNI_TASK_WIN_PIPE
        uint64_t now = (uint64_t)uni_monotonic_ns();
        if (now >= *deadline) return UNI_WIN_PIPE_DEADLINE;
        uint64_t millis = (*deadline - now - 1) / 1000000 + 1;
        if (millis < *delay) *delay = (DWORD)millis;
#else
        uint64_t now = GetTickCount64();
        if (now >= *deadline) return UNI_WIN_PIPE_DEADLINE;
        if (*deadline - now < *delay) *delay = (DWORD)(*deadline - now);
#endif
    }
    return 0;
}

static inline int uni_win_pipe_read_until(HANDLE wake, HANDLE file, uint8_t *into,
                                          uint32_t capacity, const uint64_t *deadline) {
    if ((!wake && !deadline) || wake == INVALID_HANDLE_VALUE || !file || file == INVALID_HANDLE_VALUE ||
        wake == file || (capacity && !into)) return UNI_WIN_PIPE_FAILED;
    DWORD delay;
    int stopped = uni_win_pipe_check(wake, deadline, &delay);
    if (stopped) return stopped;
    if (GetFileType(file) != FILE_TYPE_PIPE) return UNI_WIN_PIPE_FAILED;
    if (!capacity) return 0;
    for (;;) {
        /* The type query or the previous timed wait may have outlasted
           the deadline. Check again before touching the pipe. */
        stopped = uni_win_pipe_check(wake, deadline, &delay);
        if (stopped) return stopped;
        DWORD available = 0;
        BOOL ok = PeekNamedPipe(file, NULL, 0, NULL, &available, NULL);
        DWORD error = ok ? ERROR_SUCCESS : GetLastError();
        stopped = uni_win_pipe_check(wake, deadline, &delay);
        if (stopped) return stopped;
        if (!ok) return error == ERROR_BROKEN_PIPE ? 0 : UNI_WIN_PIPE_FAILED;
        if (available) {
            DWORD count;
            if (capacity > 0x40000000u) capacity = 0x40000000u;
            if (available > capacity) available = capacity;
            /* Once consumed, bytes win over a racing cancellation. */
            if (ReadFile(file, into, available, &count, NULL)) return (int)count;
            return GetLastError() == ERROR_BROKEN_PIPE ? 0 : UNI_WIN_PIPE_FAILED;
        }
        if (!wake) { Sleep(delay); continue; }
        DWORD ready = WaitForSingleObject(wake, delay);
        if (ready == WAIT_OBJECT_0) return UNI_WIN_PIPE_CANCELLED;
        if (ready != WAIT_TIMEOUT) return UNI_WIN_PIPE_FAILED;
    }
}
#endif
