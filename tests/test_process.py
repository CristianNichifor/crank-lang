"""core:process: run a child, capture its output, and E209 on both Wasm backends."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.interpreter import os_process

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = '''import "core:byte_builder"
import "core:process"

error Error { include process.Error }

fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    mut command = try process.command(mut heap, "sh")
    try process.add(mut command, "-c")
    try process.add(mut command, "printf out; printf error >&2; exit 3")
    mut output = try byte_builder.new(mut heap)
    mut errors = try byte_builder.new(mut heap)
    let status = try process.run(host.process, command, mut output, mut errors)
    let out = byte_builder.into_bytes(move output)
    let err = byte_builder.into_bytes(move errors)
    print(status, out.len, err.len, out[0] == 'o', err[0] == 'e')
    mut killed = try process.command(mut heap, "sh")
    try process.add(mut killed, "-c")
    try process.add(mut killed, "kill -9 $$")
    mut more = try byte_builder.new(mut heap)
    mut less = try byte_builder.new(mut heap)
    print(try process.run(host.process, killed, mut more, mut less))
    let missing = try process.command(mut heap, "crank-no-such-program-here")
    let refused = process.run(host.process, missing, mut more, mut less) catch |e| {
        print(e == process.Error.ProgramNotFound)
        return
    }
}
'''
EXPECTED = "3 3 5 true true\n137\ntrue\n"
WINDOWS = sys.platform == "win32"
# The Windows run uses a real child and an ordinary DWORD exit code. Keep
# the POSIX shell and its SIGKILL case on Unix.
WINDOWS_PROGRAM = (PROGRAM.replace('"sh"', '"python"')
                   .replace("printf out; printf error >&2; exit 3",
                            "import sys; sys.stdout.write('out'); sys.stderr.write('error'); sys.exit(3)")
                   .replace("kill -9 $$", "import sys; sys.exit(137)"))
VALID_COMMAND = sys.executable.encode("utf-8") + b"\0" if WINDOWS else b"true\0"


# Fault the second exclusive file creation and the second CRT conversion.
# The same executable acts as the child so the probe needs no shell.
WINDOWS_CAPTURE = r"""
#include <assert.h>
#include <direct.h>
#include <fcntl.h>
#include <io.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <windows.h>
#include "c_process_windows_args.h"
#include "c_process_windows_spawn.h"
typedef uint8_t uni_u8;
typedef uint64_t uni_u64;
typedef int32_t uni_i32;
static HANDLE files[2];
static int attempts, fault;

static HANDLE create_capture(LPCWSTR path, DWORD access, DWORD share, LPSECURITY_ATTRIBUTES security,
                             DWORD creation, DWORD flags, HANDLE pattern) {
    if (fault && creation==CREATE_NEW) {
        assert(attempts<2 && !share && !security && (flags&FILE_FLAG_DELETE_ON_CLOSE));
        ++attempts;
        if (attempts==2 && fault==1) {
            SetLastError(ERROR_ACCESS_DENIED);
            return INVALID_HANDLE_VALUE;
        }
    }
    HANDLE file=CreateFileW(path,access,share,security,creation,flags,pattern);
    if (fault && creation==CREATE_NEW) {
        assert(file!=INVALID_HANDLE_VALUE);
        files[attempts-1]=file;
    }
    return file;
}
static int take(intptr_t file, int flags) {
    if (fault==2 && attempts==2) return -1;
    return _open_osfhandle(file,flags);
}
#define CreateFileW create_capture
#define _open_osfhandle take
#include "c_process_windows_runtime.h"
#undef _open_osfhandle
#undef CreateFileW

int main(int argc, char **argv) {
    if (argc==2) {
        if (!strcmp(argv[1],"marker")) return _mkdir("marker");
        DWORD n;
        char byte;
        assert(!ReadFile(GetStdHandle(STD_INPUT_HANDLE),&byte,1,&n,NULL) || n==0);
        assert(WriteFile(GetStdHandle(STD_OUTPUT_HANDLE),"out",3,&n,NULL) && n==3);
        assert(WriteFile(GetStdHandle(STD_ERROR_HANDLE),"err",3,&n,NULL) && n==3);
        return 0;
    }
    const uni_u8 words[]=".\\capture.exe\0marker";
    uni_u8 handles[8];
    for (fault=1; fault<=2; ++fault) {
        attempts=0;
        memset(handles,'?',sizeof handles);
        assert(uni_process_run(words,sizeof words,handles,sizeof handles)==-1);
        assert(!memcmp(handles,"????????",8));
        assert(attempts==2 && GetFileAttributesW(L"marker")==INVALID_FILE_ATTRIBUTES);
        for (int i=0; i<fault; ++i) {
            DWORD flags=0;
            assert(!GetHandleInformation(files[i],&flags) && GetLastError()==ERROR_INVALID_HANDLE);
        }
    }
    fault=0;
    assert(_close(0)==0 && _close(1)==0 && _close(2)==0);
    const uni_u8 emit[]=".\\capture.exe\0emit";
    assert(uni_process_run(emit,sizeof emit,handles,sizeof handles)==0);
    for (int i=0; i<2; ++i) {
        unsigned fd=0;
        for (int k=3; k>=0; --k) fd=(fd<<8)|handles[4*i+k];
        DWORD flags=0;
        assert(fd>2 && GetHandleInformation((HANDLE)_get_osfhandle(fd),&flags));
        assert(!(flags&HANDLE_FLAG_INHERIT));
        char text[8];
        assert(_read(fd,text,sizeof text)==3 && !memcmp(text,i ? "err" : "out",3));
        assert(_close(fd)==0);
    }
    DWORD streams[3]={STD_INPUT_HANDLE,STD_OUTPUT_HANDLE,STD_ERROR_HANDLE};
    for (int i=0; i<3; ++i) {
        HANDLE current=GetStdHandle(streams[i]);
        assert(!current || current==INVALID_HANDLE_VALUE);
    }
    return 0;
}
"""


class ProcessTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder)
        self.source = self.folder / "main.crk"
        self.source.write_text(WINDOWS_PROGRAM if WINDOWS else PROGRAM)
        if WINDOWS:
            path = os.pathsep.join((str(self.folder), str(Path(sys.executable).parent), os.environ["PATH"]))
            self.enterContext(patch.dict(os.environ, PATH=path))

    def provide_true(self):
        if WINDOWS:
            # Keep the five-byte command (including its NUL) for the exact
            # arena growth boundary. Reject any leaked argument as well.
            source = self.folder / "true.c"
            source.write_text("int main(int argc, char **argv) { return argc != 1; }\n")
            subprocess.run(["clang", source, "-o", self.folder / "true.exe"], check=True, timeout=30)

    def crank(self, *arguments):
        return subprocess.run([sys.executable, str(ROOT / "crank.py"), *arguments], cwd=self.folder, capture_output=True, text=True, timeout=300)

    def test_interpreter_and_native_agree(self):
        for backend in ("interpreter", "native"):
            with self.subTest(backend=backend):
                done = self.crank("run", "--backend", backend, str(self.source))
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertTrue(done.stdout.startswith(EXPECTED), done.stdout)

    def test_inherited_streams_carry_what_the_child_writes(self):
        script = ("import sys; sys.stdout.write('child ' + sys.stdin.read()); sys.stderr.write('problem'); sys.exit(3)"
                  if WINDOWS else "read line; echo child $line; printf problem >&2; exit 3")
        self.source.write_text('''import "core:fs"
import "core:process"
import "core:net"
import "core:random"

// No variant of core:process shares its name with one of another module.
error Error { include fs.Error, include process.WaitError }
error Others { include net.Error, include random.Error, include process.WaitError }

fn start(host: ref Host, name: []u8, script: []u8) -> Error!i32 {
    mut heap = system_allocator()
    mut command = try process.command(mut heap, name)
    try process.add(mut command, "-c")
    try process.add(mut command, script)
    return try process.run_inherit(host.process, command)
}

fn main(host: Host) -> Error!void {
    print("before")
    print("status", try start(host, "SHELL", "SCRIPT"))
    let status = start(host, "crank-no-such-program-here", "") catch |why| {
        print(why == Error.ProgramNotFound)
        return
    }
    print(status)
}
'''.replace("SHELL", "python" if WINDOWS else "sh").replace("SCRIPT", script))
        for backend in ("interpreter", "native"):
            with self.subTest(backend=backend):
                done = subprocess.run([sys.executable, str(ROOT / "crank.py"), "run", "--backend", backend, str(self.source)],
                                      cwd=self.folder, input="in\n", capture_output=True, text=True, timeout=300)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertTrue(done.stdout.startswith("before\nchild in\nstatus 3\ntrue\n"), done.stdout)
                self.assertIn("problem", done.stderr)

    def test_rejected_argument_does_not_change_the_command(self):
        self.provide_true()
        program = '''import "core:byte_builder"
import "core:process"
import "base:mem"

error Error { include process.Error, include mem.ArenaError }

fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    mut command = try process.command(mut heap, "printf")
    try process.add(mut command, "%s")
    process.add(mut command, [3]u8 { 'x', 0, 'y' }) catch |why| {
        assert(why == process.Error.ProcessFailed)
    }
    try process.add(mut command, "ok")
    mut output = try byte_builder.new(mut heap)
    mut errors = try byte_builder.new(mut heap)
    assert_equal(try process.run(host.process, command, mut output, mut errors), 0)
    let out = byte_builder.into_bytes(move output)
    assert(view(out) == "ok")

    // With arena storage retained at each growth, capacities 64, 128 and
    // 256 fit. A bulk append reserving 255 before the terminator would fail.
    mut fitting = try arena(mut heap, 560)
    mut large = try process.command(mut fitting, [63]u8 { repeat 'x' })
    try process.add(mut large, [191]u8 { repeat 'b' })

    mut space = try arena(mut heap, 128)
    mut small = try process.command(mut space, "true")
    // The 5-byte command grows to 10 and then 20 bytes. Only the
    // terminator fails. The next addition fails in the argument itself.
    mut refused = false
    process.add(mut small, [15]u8 { repeat 'b' }) catch |why| {
        assert(why == process.Error.OutOfMemory)
        refused = true
    }
    assert(refused)
    process.add(mut small, [256]u8 { repeat 'a' }) catch |why| {
        assert(why == process.Error.OutOfMemory)
        mut more = try byte_builder.new(mut heap)
        assert_equal(try process.run(host.process, small, mut more, mut errors), 0)
        return
    }
    assert(false)
}
'''
        if WINDOWS:
            program = program.replace('"printf"', '"python"').replace(
                '    try process.add(mut command, "%s")',
                '    try process.add(mut command, "-c")\n'
                '    try process.add(mut command, "import sys; assert sys.argv[1:] == [\'ok\']; sys.stdout.write(sys.argv[1])")')
        self.source.write_text(program)
        for backend in ("interpreter", "native"):
            with self.subTest(backend=backend):
                done = self.crank("run", "--backend", backend, str(self.source))
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_failed_close_reports_failed_after_releasing_both_captures(self):
        from crank_lang.interpreter.runtime import Interpreter
        from tools.checks.conformance import checked

        self.source.write_text('''import "core:byte_builder"
import "core:process"

error Error { include process.Error }

fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    let program = try process.command(mut heap, "true")
    mut output = try byte_builder.new(mut heap)
    mut errors = try byte_builder.new(mut heap)
    let status = process.run(host.process, program, mut output, mut errors) catch |why| {
        print(why == process.Error.ProcessFailed)
        return
    }
    print(status)
}
''')
        ir = checked(self.source)

        def capture(words, handles):
            handles[:] = (41).to_bytes(4, "little") + (42).to_bytes(4, "little")
            return 0

        for failures in ([OSError(), None], [None, OSError()], [OSError(), OSError()]):
            with self.subTest(failures=failures):
                lines = []
                vm = Interpreter(ir, lines.append)
                with (patch.object(os_process, "run", capture),
                      patch.object(os, "read", return_value=b""),
                      patch.object(os, "close", side_effect=failures) as close):
                    vm.run()
                self.assertEqual([call.args for call in close.call_args_list], [(41,), (42,)])
                self.assertEqual(lines, ["true"])

    def test_capture_setup_failure_releases_handles(self):
        handles = bytearray(b"?" * 8)
        with patch.object(os_process.tempfile, "TemporaryFile", side_effect=OSError):
            self.assertEqual(os_process.run(VALID_COMMAND, handles), os_process.FAILED)
        with (patch.object(os_process.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)),
              patch.object(os_process.os, "dup", side_effect=[123, OSError()]),
              patch.object(os_process.os, "close") as close):
            self.assertEqual(os_process.run(VALID_COMMAND, handles), os_process.FAILED)
            close.assert_called_once_with(123)
        self.assertEqual(handles, b"?" * 8)

    def test_capture_honors_unusable_tmpdir(self):
        handles = bytearray(b"?" * 8)
        with patch.dict(os.environ, {"TMPDIR": str(self.folder / "missing")}):
            self.assertEqual(os_process.run(VALID_COMMAND, handles), os_process.FAILED)
        self.assertEqual(handles, b"?" * 8)

    def test_interpreter_capture_with_closed_standard_streams(self):
        subprocess.run([sys.executable, "-c", r"""
import os, sys
from crank_lang.interpreter import os_process
for fd in (0, 1, 2):
    os.close(fd)
handles = bytearray(8)
command = b"sh\0-c\0printf out; printf err >&2\0"
if os.name == "nt":
    command = (sys.executable.encode("utf-8") + b"\0-c\0import sys; assert not sys.stdin.buffer.read(1); "
               b"sys.stdout.write('out'); sys.stderr.write('err')\0")
assert os_process.run(command, handles) == 0
for offset, expected in ((0, b"out"), (4, b"err")):
    fd = int.from_bytes(handles[offset:offset+4], "little")
    assert os.read(fd, 10) == expected
    assert fd > 2 and not os.get_inheritable(fd)
    os.close(fd)
"""], cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=10)

    def test_native_capture_setup_failure_prevents_spawn(self):
        # Fail to create or to unlink the second file. Every descriptor must close, and a child
        # must never write to a still-named output file or see one that is not close-on-exec yet.
        source = self.folder / "capture.c"
        source.write_text(WINDOWS_CAPTURE if WINDOWS else r"""
#define _GNU_SOURCE 1
#define _DARWIN_C_SOURCE 1
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wunused-function"
#include "c_runtime.h"
#include "c_files_runtime.h"
#pragma clang diagnostic pop
static int files[2], count, refuse_unlink;
static int capture(char *name, int flags) {
    assert(count < 2);
    if (count == 1 && refuse_unlink == 0) { errno = EMFILE; return files[count++] = -1; }
    return files[count++] = mkostemp(name, flags);
}
static int remove_name(const char *name) {
    assert(fcntl(files[count-1], F_GETFD) & FD_CLOEXEC);
    if (count == 2 && refuse_unlink == 1) { errno = EACCES; return -1; }
    return unlink(name);
}
#include <sys/wait.h>
#include <sys/resource.h>
static int wait_fault;
static pid_t check_wait(pid_t child, int *status, int flags) {
    if (wait_fault == 2 && flags == WNOHANG) { errno = EIO; return -1; }
    return waitpid(child, status, flags);
}
#ifdef __linux__
static int request_kill(pid_t child, int sig) {
    if (wait_fault == 3) { errno = EPERM; return -1; }
    return kill(child, sig);
}
#define kill request_kill
static int fail_capture;
static ssize_t store(int fd, const void *data, size_t size) {
    if (fail_capture) { errno = ENOSPC; return -1; }
    return write(fd, data, size);
}
#define write store
#endif
#define waitpid check_wait
#define clock_gettime(id, ts) (wait_fault == 1 ? -1 : clock_gettime(id, ts))
#define mkostemp capture
#define unlink remove_name
#include "c_process_runtime.h"
#undef waitpid
#undef clock_gettime
int main(void) {
    const uni_u8 words[] = "sh\0-c\0echo started > marker";
    uni_u8 handles[8];
    for (refuse_unlink = 0; refuse_unlink <= 1; ++refuse_unlink) {
        count = 0;
        memset(handles, '?', sizeof handles);
        assert(uni_process_run(words, sizeof words, handles, sizeof handles) == -1);
        assert(!memcmp(handles, "????????", 8));
        assert(count == 2 && access("marker", F_OK) == -1);
        for (int i = 0; i < count; ++i)
            assert(fcntl(files[i], F_GETFD) == -1 && errno == EBADF);
    }

    /* A zero budget still launches. Before returning the timeout, the
       runtime must collect the child, even if it is still starting. */
    refuse_unlink = -1;
    const uni_u8 slow[] = "sh\0-c\0exec sleep 30";
    for (wait_fault = 0; wait_fault <= 2; ++wait_fault) {
        count = 0;
        uni_u8 timed[12] = "????????";
        int expected = wait_fault ? -1 : -6;
        assert(uni_process_run(slow, sizeof slow, timed, sizeof timed) == expected);
        assert(!memcmp(timed, "????????", 8));
        assert(waitpid(-1, NULL, WNOHANG) == -1 && errno == ECHILD);
        assert(count == 2);
        for (int i = 0; i < count; ++i)
            assert(fcntl(files[i], F_GETFD) == -1 && errno == EBADF);
    }

#ifdef __linux__
    /* If termination is refused, release the pipe readers before the
       blocking wait. This finite writer cannot finish on a full pipe. */
    count = 0;
    wait_fault = 3;
    uni_u8 refused[20] = "????????";
    const uni_u8 writer[] = "head\0-c\0" "4194304\0/dev/zero";
    assert(uni_process_run(writer, sizeof writer, refused, sizeof refused) == -1);
    assert(!memcmp(refused, "????????", 8));
    assert(waitpid(-1, NULL, WNOHANG) == -1 && errno == ECHILD);

    wait_fault = count = 0;
    uni_u8 bounded[16] = "????????";
    bounded[8] = 3;
    const uni_u8 flood[] = "sh\0-c\0head -c 1048576 /dev/zero >&2; head -c 1048576 /dev/zero";
    assert(uni_process_run(flood, sizeof flood, bounded, sizeof bounded) == 0);
    for (int i = 0; i < 2; ++i) {
        assert(lseek(files[i], 0, SEEK_END) == 4);
        assert(close(files[i]) == 0);
    }

    /* After exit only the truncation byte is needed from this snapshot. */
    uni_process_stream final[2] = {{-1, -1, STDOUT_FILENO, 1}, {-1, -1, -1, 0}};
    assert(uni_process_pipe(final) == 0);
    assert(write(final[0].writer, "abcd", 4) == 4);
    assert(uni_process_finish(final) == 0);
    char rest[4];
    assert(read(final[0].reader, rest, sizeof rest) == 3 && !memcmp(rest, "bcd", 3));
    assert(close(final[0].reader) == 0 && close(final[0].writer) == 0);

    /* The backing file belongs to this process. Exceeding its file limit
       must fail the capture without signalling the host or losing the child. */
    struct rlimit original;
    assert(getrlimit(RLIMIT_FSIZE, &original) == 0);
    struct rlimit small = {8, original.rlim_max};
    assert(setrlimit(RLIMIT_FSIZE, &small) == 0);
    assert(signal(SIGXFSZ, SIG_DFL) != SIG_ERR);
    const uni_u8 too_large[] = "sh\0-c\0printf x >> attempts; exec /usr/bin/printf abcdefghi";
    count = 0;
    memset(bounded, '?', 8);
    bounded[8] = 16;
    assert(uni_process_run(too_large, sizeof too_large, bounded, sizeof bounded) == -1);
    assert(!memcmp(bounded, "????????", 8));
    assert(waitpid(-1, NULL, WNOHANG) == -1 && errno == ECHILD);
    assert(setrlimit(RLIMIT_FSIZE, &original) == 0);
    int attempts = open("attempts", O_RDONLY);
    assert(attempts >= 0 && lseek(attempts, 0, SEEK_END) == 1 && close(attempts) == 0);
    assert(unlink("attempts") == 0);

    /* Once the first byte arrives, failure must kill and reap, never retry. */
    count = 0;
    fail_capture = 1;
    memset(bounded, '?', 8);
    const uni_u8 noisy[] = "sh\0-c\0printf x >> log; printf abc; exec sleep 30";
    assert(uni_process_run(noisy, sizeof noisy, bounded, sizeof bounded) == -1);
    assert(!memcmp(bounded, "????????", 8));
    assert(waitpid(-1, NULL, WNOHANG) == -1 && errno == ECHILD);
    for (int i = 0; i < count; ++i)
        assert(fcntl(files[i], F_GETFD) == -1 && errno == EBADF);
    int log = open("log", O_RDONLY);
    assert(log >= 0 && lseek(log, 0, SEEK_END) == 1 && close(log) == 0);
    assert(unlink("log") == 0);
#endif

    /* The two captures must stay separate even if mkostemp can take fd 0
       and fd 1, and the parent must not acquire new standard streams. */
    count = 0;
    refuse_unlink = -1;
    assert(close(0) == 0 && close(1) == 0);
    const uni_u8 emit[] = "sh\0-c\0printf out; printf err >&2";
    assert(uni_process_run(emit, sizeof emit, handles, sizeof handles) == 0);
    for (int i = 0; i < 2; ++i) {
        unsigned fd = 0;
        for (int k = 3; k >= 0; --k) fd = (fd << 8) | handles[4*i+k];
        char text[8];
        assert(read(fd, text, sizeof text) == 3);
        assert(!memcmp(text, i ? "err" : "out", 3));
        assert(fd > 2 && (fcntl(fd, F_GETFD) & FD_CLOEXEC));
        assert(close(fd) == 0);
        assert(fcntl(i, F_GETFD) == -1 && errno == EBADF);
    }
}
""")
        binary = self.folder / ("capture.exe" if WINDOWS else "capture")
        subprocess.run(["clang", "-std=c11", "-Wall", "-Werror", "-I", ROOT / "runtime/c",
                        source, "-o", binary], check=True, timeout=30)
        subprocess.run([binary], cwd=self.folder, env={**os.environ, "TMPDIR": str(self.folder)},
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                       check=True, timeout=10)
        if WINDOWS:
            self.assertEqual(list(self.folder.glob("crank-*.tmp")), [])

    def test_wasm_backends_refuse_the_import(self):
        for backend in ("wasm", "direct-wasm"):
            with self.subTest(backend=backend):
                done = self.crank("run", "--backend", backend, str(self.source))
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("E209", done.stderr)
                self.assertIn("main.crk:2:1", done.stderr)

    def test_library_needs_the_process_permission(self):
        self.provide_true()
        library = self.folder / "lib"
        library.mkdir()
        (library / "run.crk").write_text('import "core:byte_builder"\nimport "core:host"\nimport "core:process"\n'
                                         'pub fn act(access: ref host.ProcessAccess) -> process.Error!i32 {\nmut heap = system_allocator()\n'
                                         'let command = try process.command(mut heap, "true")\nmut a = try byte_builder.new(mut heap)\n'
                                         'mut b = try byte_builder.new(mut heap)\nreturn try process.run(access, command, mut a, mut b)\n}\n')
        self.source.write_text('import "lib:run"\nimport "core:process"\nerror Error { include process.Error }\n'
                               'fn main(host: Host) -> Error!void {\nprint(try run.act(host.process))\n}\n')
        for allowed, expected in (('[]', 'E410'), ('["process"]', None)):
            with self.subTest(allowed=allowed):
                (self.folder / "crank.toml").write_text(f'[collections]\nlib = "lib"\n\n[permissions]\nproject = ["process", "output"]\nlib = {allowed}\n')
                done = self.crank("run", "--unlocked", str(self.source))
                if expected: self.assertIn(expected, done.stdout + done.stderr)
                else: self.assertEqual((done.returncode, done.stdout.splitlines()[:1]), (0, ["0"]), done.stderr)

    def test_a_library_that_shares_the_streams_needs_their_permissions(self):
        library = self.folder / "lib"
        library.mkdir()
        (library / "run.crk").write_text('import "core:host"\nimport "core:process"\n'
                                         'pub fn act(access: ref host.ProcessAccess) -> process.Error!i32 {\nmut heap = system_allocator()\n'
                                         'let command = try process.command(mut heap, "true")\nreturn try process.run_inherit(access, command)\n}\n')
        self.source.write_text('import "lib:run"\nimport "core:process"\nerror Error { include process.Error }\n'
                               'fn main(host: Host) -> Error!void {\nprint(try run.act(host.process))\n}\n')
        rights = ["process", "input", "output"]
        for missing in (*rights, None):
            with self.subTest(missing=missing):
                allowed = json.dumps([right for right in rights if right != missing])
                (self.folder / "crank.toml").write_text(f'[collections]\nlib = "lib"\n\n[permissions]\nproject = {json.dumps(rights)}\nlib = {allowed}\n')
                done = self.crank("check", "--unlocked", str(self.source))
                if missing: self.assertIn("E410", done.stdout + done.stderr)
                else: self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
