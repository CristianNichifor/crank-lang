/* Private Win32 byte-pipe probe. The host supplies a connected read handle
   opened with FILE_FLAG_OVERLAPPED (not CreatePipe), without a completion
   port, and a sticky manual-reset cancellation event. Both handles and the
   destination remain live through return. No other user may cancel this I/O.
   The deadline uses absolute GetTickCount64 milliseconds, or NULL. */
#if defined(_WIN32) && !defined(UNI_CANCEL_WINDOWS_OVERLAPPED_H)
#define UNI_CANCEL_WINDOWS_OVERLAPPED_H
#include "c_cancel_windows_pipe.h"

static inline int uni_win_overlapped_read_until(HANDLE wake, HANDLE file, uint8_t *into,
                                               uint32_t capacity, const uint64_t *deadline) {
    if (!wake || wake == INVALID_HANDLE_VALUE || !file || file == INVALID_HANDLE_VALUE ||
        wake == file || (capacity && !into)) return UNI_WIN_PIPE_FAILED;
    DWORD unused;
    int stopped = uni_win_pipe_check(wake, deadline, &unused);
    if (stopped) return stopped;
    if (GetFileType(file) != FILE_TYPE_PIPE) return UNI_WIN_PIPE_FAILED;
    if (!capacity) return 0;
    stopped = uni_win_pipe_check(wake, deadline, &unused);
    if (stopped) return stopped;
    OVERLAPPED op = {0};
    op.hEvent = CreateEventW(NULL, TRUE, FALSE, NULL);
    if (!op.hEvent) return UNI_WIN_PIPE_FAILED;
    /* A stop during setup must leave ready data untouched. There is
       no request to cancel or drain until ReadFile has been issued. */
    stopped = uni_win_pipe_check(wake, deadline, &unused);
    if (stopped) {
        CloseHandle(op.hEvent);
        return stopped;
    }

    DWORD count = 0;
    if (capacity > 0x40000000u) capacity = 0x40000000u;
    BOOL ok = ReadFile(file, into, capacity, &count, &op);
    DWORD error = ok ? ERROR_SUCCESS : GetLastError();
    if (error == ERROR_IO_PENDING) {
        HANDLE events[] = {wake, op.hEvent};
        for (;;) {
            DWORD timeout = INFINITE;
            if (deadline) {
                uint64_t now = GetTickCount64();
                uint64_t left = *deadline > now ? *deadline - now : 0;
                timeout = left >= INFINITE ? INFINITE - 1 : (DWORD)left;
            }
            DWORD ready = WaitForMultipleObjects(2, events, FALSE, timeout);
            if (ready == WAIT_OBJECT_0 + 1) break;
            if (ready == WAIT_TIMEOUT && deadline && GetTickCount64() < *deadline) continue;
            stopped = ready == WAIT_OBJECT_0 ? UNI_WIN_PIPE_CANCELLED :
                      ready == WAIT_TIMEOUT ? UNI_WIN_PIPE_DEADLINE : UNI_WIN_PIPE_FAILED;
            /* Target this request alone. Cancellation can lose to completion,
               and even a successful CancelIoEx does not release the buffer. */
            CancelIoEx(file, &op);
            break;
        }
    }
    if (ok || error == ERROR_IO_PENDING) {
        ok = GetOverlappedResult(file, &op, &count, TRUE);
        error = ok ? ERROR_SUCCESS : GetLastError();
    }
    CloseHandle(op.hEvent);
    if (ok) return (int)count;
    if (error == ERROR_BROKEN_PIPE) return 0;
    if (error == ERROR_OPERATION_ABORTED && stopped) return stopped;
    return UNI_WIN_PIPE_FAILED;
}
#endif
