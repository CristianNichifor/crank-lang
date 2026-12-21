"""Isolated Win32 pipe cancellation, outside generated programs."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
HARNESS = r'''
#define _WIN32_WINNT 0x0601
#include <assert.h>
#include <windows.h>

/* Observe entry to a nonzero wait without depending on thread startup time. */
static HANDLE waiting;
static DWORD observe_wait(HANDLE handle, DWORD timeout) {
    if (timeout) assert(SetEvent(waiting));
    return WaitForSingleObject(handle, timeout);
}
#define WaitForSingleObject observe_wait
#include "c_cancel_windows_pipe.h"
#undef WaitForSingleObject

struct reader { HANDLE wake, input; uint8_t byte; int result; };

static DWORD WINAPI read_one(void *arg) {
    struct reader *r = arg;
    r->result = uni_win_pipe_read_until(r->wake, r->input, &r->byte, 1, NULL);
    return 0;
}

int main(void) {
    HANDLE input, output;
    assert(CreatePipe(&input, &output, NULL, 0));
    HANDLE wake = CreateEventW(NULL, TRUE, FALSE, NULL);
    waiting = CreateEventW(NULL, TRUE, FALSE, NULL);
    assert(wake && waiting);
    struct reader r = {wake, input, 42, 0};
    HANDLE thread = CreateThread(NULL, 0, read_one, &r, 0, NULL);
    assert(thread);
    assert(WaitForSingleObject(waiting, 5000) == WAIT_OBJECT_0);
    assert(SetEvent(wake));
    assert(WaitForSingleObject(thread, 1000) == WAIT_OBJECT_0);
    assert(r.result == UNI_WIN_PIPE_CANCELLED && r.byte == 42);
    assert(CloseHandle(thread));

    DWORD written;
    assert(WriteFile(output, "xy", 2, &written, NULL) && written == 2);
    uint64_t deadline = 0;
    assert(uni_win_pipe_read_until(wake, input, &r.byte, 1, &deadline) == UNI_WIN_PIPE_CANCELLED);
    assert(ResetEvent(wake));
    assert(uni_win_pipe_read_until(wake, input, &r.byte, 1, &deadline) == UNI_WIN_PIPE_DEADLINE);
    assert(r.byte == 42);
    assert(uni_win_pipe_read_until(wake, input, NULL, 0, NULL) == 0);
    assert(uni_win_pipe_read_until(wake, input, &r.byte, 1, NULL) == 1 && r.byte == 'x');
    uint8_t bytes[2] = {0, 7};
    assert(uni_win_pipe_read_until(wake, input, bytes, 2, NULL) == 1);
    assert(bytes[0] == 'y' && bytes[1] == 7);
    deadline = GetTickCount64() + 30;
    assert(uni_win_pipe_read_until(wake, input, bytes, 2, &deadline) == UNI_WIN_PIPE_DEADLINE);
    assert(GetTickCount64() >= deadline);
    assert(CloseHandle(output));
    assert(uni_win_pipe_read_until(wake, input, bytes, 2, NULL) == 0);
    assert(CloseHandle(input));
    assert(CloseHandle(waiting));
    assert(CloseHandle(wake));
    return 0;
}
'''


OVERLAPPED_HARNESS = r'''
#define _WIN32_WINNT 0x0601
#include <assert.h>
#include <stdio.h>
#include <windows.h>

static HANDLE wake, input, output, completion;
static int cancelled, drained, closed;
static enum { CANCEL, TIMEOUT, RACE, DATA, SETUP } mode;

static HANDLE observe_create(LPSECURITY_ATTRIBUTES attrs, BOOL manual, BOOL initial, LPCWSTR name) {
    HANDLE event = CreateEventW(attrs, manual, initial, name);
    if (mode == SETUP) {
        assert(event && SetEvent(wake));
        completion = event;
    }
    return event;
}

static void send_byte(void) {
    DWORD written;
    assert(WriteFile(output, "x", 1, &written, NULL) && written == 1);
}

/* Force each outcome only after a real read has returned ERROR_IO_PENDING. */
static DWORD observe_wait(DWORD count, const HANDLE *events, BOOL all, DWORD timeout) {
    assert(count == 2 && !all && events[0] == wake);
    completion = events[1];
    if (mode == RACE || mode == DATA) {
        send_byte();
        assert(WaitForSingleObject(completion, 5000) == WAIT_OBJECT_0);
    }
    if (mode == CANCEL || mode == RACE) assert(SetEvent(wake));
    return WaitForMultipleObjects(count, events, all, timeout);
}
static BOOL observe_cancel(HANDLE file, OVERLAPPED *op) {
    assert(file == input && op && op->hEvent == completion);
    ++cancelled;
    return CancelIoEx(file, op);
}
static BOOL observe_result(HANDLE file, OVERLAPPED *op, DWORD *count, BOOL wait) {
    assert(file == input && op->hEvent == completion && wait);
    BOOL ok = GetOverlappedResult(file, op, count, wait);
    ++drained;
    return ok;
}
static BOOL observe_close(HANDLE handle) {
    assert(handle != input && handle != wake && handle != output);
    if (completion) assert(handle == completion && drained == (mode != SETUP));
    ++closed;
    return CloseHandle(handle);
}
#define CreateEventW observe_create
#define WaitForMultipleObjects observe_wait
#define CancelIoEx observe_cancel
#define GetOverlappedResult observe_result
#define CloseHandle observe_close
#include "c_cancel_windows_overlapped.h"
#undef CreateEventW
#undef CloseHandle

int main(void) {
    char name[128];
    snprintf(name, sizeof name, "\\\\.\\pipe\\crank-read-%lu", GetCurrentProcessId());
    input = CreateNamedPipeA(name, PIPE_ACCESS_INBOUND | FILE_FLAG_OVERLAPPED,
                             PIPE_TYPE_BYTE | PIPE_WAIT, 1, 4096, 4096, 0, NULL);
    assert(input != INVALID_HANDLE_VALUE);
    output = CreateFileA(name, GENERIC_WRITE, 0, NULL, OPEN_EXISTING, 0, NULL);
    assert(output != INVALID_HANDLE_VALUE);
    wake = CreateEventW(NULL, TRUE, FALSE, NULL);
    assert(wake);

    unsigned char byte = 42;
    mode = SETUP;
    assert(uni_win_overlapped_read_until(wake, input, &byte, 1, NULL) == UNI_WIN_PIPE_CANCELLED);
    assert(completion && closed == 1 && !cancelled && !drained && byte == 42);
    assert(ResetEvent(wake));
    for (int i = 0; i < 4; ++i) {
        mode = i;
        completion = NULL;
        cancelled = drained = closed = 0;
        uint64_t deadline = GetTickCount64() + (mode == TIMEOUT ? 50 : 5000);
        int result = uni_win_overlapped_read_until(wake, input, &byte, 1, &deadline);
        assert(completion && drained == 1 && closed == 1);
        assert(cancelled == (mode != DATA));
        if (mode == CANCEL) {
            assert(result == UNI_WIN_PIPE_CANCELLED && byte == 42);
            assert(uni_win_overlapped_read_until(wake, input, &byte, 1, NULL) == UNI_WIN_PIPE_CANCELLED);
            assert(closed == 1);
        } else if (mode == TIMEOUT) {
            assert(result == UNI_WIN_PIPE_DEADLINE && byte == 42);
            assert(GetTickCount64() >= deadline);
        } else {
            assert(result == 1 && byte == 'x');
            byte = 42;
        }
        assert(ResetEvent(wake));
    }
    completion = NULL;
    assert(CloseHandle(output));
    output = NULL;
    assert(uni_win_overlapped_read_until(wake, input, &byte, 1, NULL) == 0);
    assert(closed == 2);
    assert(CloseHandle(input));
    assert(CloseHandle(wake));
    return 0;
}
'''


class WindowsPipeSetupTests(unittest.TestCase):
    def test_network_pipe_deadline_and_progress(self):
        with tempfile.TemporaryDirectory() as folder:
            exe = Path(folder) / 'net-deadline.exe'
            subprocess.run(['clang', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                            '-I', ROOT / 'runtime/c', ROOT / 'tests/support/net-win-deadline.c',
                            '-o', exe], check=True, timeout=60)
            subprocess.run([exe], cwd=folder, check=True, timeout=10)

    def test_stop_before_dispatch_and_preserve_progress(self):
        with tempfile.TemporaryDirectory() as folder:
            # The probe defines the small subset of Win32 it exercises.
            (Path(folder) / 'windows.h').touch()
            exe = Path(folder) / 'setup.exe'
            for flags in ([], ['-DUNI_TASK_WIN_PIPE=1']):
                with self.subTest(flags=flags):
                    subprocess.run(['clang', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                                    *flags, '-I', folder, '-I', ROOT / 'runtime/c',
                                    ROOT / 'tests/support/cancel-win-setup.c', '-o', exe],
                                   check=True, timeout=30)
                    subprocess.run([exe], cwd=folder, check=True, timeout=10)


@unittest.skipUnless(sys.platform == 'win32' and shutil.which('clang'), 'requires Windows and Clang')
class WindowsPipeTests(unittest.TestCase):
    def test_borrowed_pipe_cancellation(self):
        self.run_probe(HARNESS)

    def test_pending_overlapped_read(self):
        self.run_probe(OVERLAPPED_HARNESS)

    def run_probe(self, harness):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'probe.c'
            source.write_text(harness, encoding='utf-8')
            exe = source.with_suffix('.exe')
            subprocess.run(['clang', '-std=c11', '-O2', '-Wall', '-Werror', '-I', ROOT / 'runtime/c',
                            source, '-o', exe], check=True, timeout=60)
            subprocess.run([exe], check=True, timeout=15)
