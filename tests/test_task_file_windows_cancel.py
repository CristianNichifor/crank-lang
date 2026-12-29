"""Private host opt-in for generated Windows tasks holding a binary byte pipe."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend
from tools.checks.conformance import checked


FIXTURE = Path(__file__).parent.resolve() / 'fixtures/task-file-deadline.crk'

HOST = r'''
#undef NDEBUG
#include <assert.h>

static DWORD WINAPI interrupt(void *event) {
    assert(WaitForSingleObject(waiting, 5000) == WAIT_OBJECT_0);
    assert(SetEvent(event));
    return 0;
}

int main(int argc, char **argv) {
    assert(argc == 2);
    uni_binary_stdio();
    char mode = argv[1][0];
    int ends[2];
    assert(_pipe(ends, 4096, _O_BINARY) == 0);
    held = ends[0];
    HANDLE wake = CreateEventW(NULL, TRUE, FALSE, NULL);
    waiting = CreateEventW(NULL, TRUE, FALSE, NULL);
    assert(wake && waiting);
    uint64_t deadline = uni_monotonic_ns() + (mode == 'h' ? 100000000 : 60000000000ULL);
    uni_task_file_control control = {.wake=wake, .deadline=&deadline};
    if (mode != 'n') uni_task_file_single_requested = &control;
    HANDLE thread = NULL;
    if (mode == 'c') {
        thread = CreateThread(NULL, 0, interrupt, wake, 0, NULL);
        assert(thread);
    }
    if (mode == 'r') assert(SetEvent(wake));
    stop_in_lookup = mode == 'm';
    if (mode == 's') assert(_write(ends[1], "A", 1) == 1);
    if (mode == 'n' || mode == 'a' || mode == 'r' || mode == 'm') assert(_write(ends[1], "AB", 2) == 2);
    if (mode == 'e') assert(_close(ends[1]) == 0);
    // The generated defer closes held. Keep an idle descriptor to observe
    // whether either cancelled read consumed ready bytes before returning.
    int observe = mode == 'r' || mode == 'm';
    int witness = observe ? _dup(held) : -1;
    if (observe) assert(witness >= 0);
    int status = uni_run();
    if (observe) {
        char bytes[2];
        DWORD copied = 0;
        assert(PeekNamedPipe((HANDLE)_get_osfhandle(witness), bytes, 2, &copied, NULL, NULL));
        assert(copied == 2 && bytes[0] == 'A' && bytes[1] == 'B');
        assert(_close(witness) == 0);
    }
    assert(!uni_task_file_active.control && control.deadline == &deadline);
    if (mode == 'c') {
        assert(thread && WaitForSingleObject(thread, 1000) == WAIT_OBJECT_0);
        assert(CloseHandle(thread));
    }
    if (mode == 'c' || mode == 'r' || mode == 'm') assert(control.results[0] == UNI_WIN_PIPE_CANCELLED);
    if (mode == 'm') assert(lookups == 1 && !peeks);
    if (mode == 'a') assert(peeks == 2);
    if (mode == 's' || mode == 'h') assert(control.results[0] == UNI_WIN_PIPE_DEADLINE);
    if (mode == 'a') assert(control.results[0] == 1);
    if (mode == 'e') assert(control.results[0] == 0);
    if (mode == 's' || mode == 'c') assert(WaitForSingleObject(waiting, 0) == WAIT_OBJECT_0);
    uni_task_file_single_requested = NULL;
    if (mode != 'e') assert(_close(ends[1]) == 0);
    assert(CloseHandle(waiting));
    assert(CloseHandle(wake));
    return status;
}
'''


def program():
    with patch.object(backend, 'TASK_FILE_PAIR_EXPERIMENT', True), \
            patch.object(backend, 'TASK_FILE_CANCEL_EXPERIMENT', True):
        source, _ = backend.CBackend(checked(FIXTURE)).generate()
    # Supply a real CRT pipe in place of the fixture's "held" file. All
    # rights, loans, reads, joins and the deferred close remain generated.
    marker = 'static int uni_sys_open(const wchar_t *name, int flags) {'
    source = source.replace(marker, '#include <wchar.h>\nstatic int held;\n' + marker +
                            '\n    if (!wcscmp(name, L"held")) return held;')
    # The signal thread must see an actual empty-pipe wait first.
    source = source.replace('static inline int uni_win_pipe_read_until(',
                            'static HANDLE waiting;\nstatic int stop_in_lookup, lookups, peeks;\n'
                            'static inline int uni_win_pipe_read_until(')
    # Signal immediately after a real metadata query, before probing ready data.
    marker = 'if (GetFileType(file) != FILE_TYPE_PIPE) return UNI_WIN_PIPE_FAILED;'
    source = source.replace(marker, marker + '\n    ++lookups; if (stop_in_lookup) SetEvent(wake);')
    source = source.replace('BOOL ok = PeekNamedPipe(', '++peeks; BOOL ok = PeekNamedPipe(')
    source = source.replace('DWORD ready = WaitForSingleObject(wake, delay);',
                            'SetEvent(waiting);\n        DWORD ready = WaitForSingleObject(wake, delay);')
    return source.replace('int main(void)', 'int original(void)') + HOST


def check_modes(test, command):
    expired = 'Error.DeadlineExceeded\n33\n'
    cancelled = 'Error.Cancelled\n33\n'
    for mode, rest in [('c', cancelled * 2), ('r', cancelled * 2), ('m', cancelled * 2),
                       ('h', expired * 2), ('s', '65\nError.DeadlineExceeded\n65\n'), ('e', '33\n33\n'),
                       ('a', '65\n66\n'), ('n', '65\n66\n')]:
        with test.subTest(mode=mode):
            run = subprocess.run([*command, mode], text=True, capture_output=True, timeout=15)
            test.assertEqual(run.returncode, 0, run.stderr)
            test.assertEqual(run.stdout, expired + rest)
            test.assertEqual(run.stderr, '')


@unittest.skipUnless(sys.platform == 'win32' and shutil.which('clang'), 'Windows Clang')
class WindowsTaskFileTests(unittest.TestCase):
    def test_interrupt_generated_read(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'program.c'
            source.write_text(program(), encoding='utf-8')
            binary = source.with_suffix('.exe')
            subprocess.run(['clang', '-std=c11', '-DUNI_THREADS=1', '-O2', source, '-o', binary],
                           check=True, timeout=60)
            check_modes(self, [binary])

    def test_public_deadline_waits_without_a_wake(self):
        emitter = backend.CBackend(checked(FIXTURE))
        emitter.windows_files = emitter.file_read_deadlines = emitter.task_file_cancel_experiment = True
        source, _ = emitter.generate()
        marker = 'static int uni_sys_open(const wchar_t *name, int flags) {'
        source = source.replace(marker, '#include <wchar.h>\nstatic int held;\n' + marker +
                                '\n    if (!wcscmp(name, L"held")) return held;')
        source = source.replace('int main(void)', 'int original(void)') + r'''
#undef NDEBUG
#include <assert.h>

int main(void) {
    uni_binary_stdio();
    int ends[2];
    assert(_pipe(ends, 4096, _O_BINARY) == 0);
    held = ends[0];
    assert(_write(ends[1], "A", 1) == 1);
    int status = uni_run();
    assert(!uni_task_file_active.control);
    assert(_close(ends[1]) == 0);
    return status;
}
'''
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'program.c'
            path.write_text(source, encoding='utf-8')
            binary = path.with_suffix('.exe')
            subprocess.run(['clang', '-std=c11', '-O2', path, '-o', binary], check=True, timeout=60)
            run = subprocess.run([binary], text=True, capture_output=True, timeout=15)
            self.assertEqual((run.returncode, run.stdout, run.stderr),
                             (0, 'Error.DeadlineExceeded\n33\n65\nError.DeadlineExceeded\n65\n', ''))
