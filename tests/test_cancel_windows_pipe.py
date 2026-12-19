"""Isolated Win32 anonymous pipe cancellation, outside generated programs."""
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


class WindowsPipeTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'win32' and shutil.which('clang'), 'requires Windows and Clang')
    def test_borrowed_pipe_cancellation(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'probe.c'
            source.write_text(HARNESS, encoding='utf-8')
            exe = source.with_suffix('.exe')
            subprocess.run(['clang', '-std=c11', '-O2', '-Wall', '-Werror', '-I', ROOT / 'runtime/c',
                            source, '-o', exe], check=True, timeout=60)
            subprocess.run([exe], check=True, timeout=15)
