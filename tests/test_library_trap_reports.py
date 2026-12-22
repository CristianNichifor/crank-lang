"""A native library with C exports reports a trap, in --release too, and its host may take the report."""

import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"
TRAP_CODES = (0xC000001D, 0x80000003) if WINDOWS else (-signal.SIGILL, -signal.SIGTRAP)
HOST_EXE = "host.exe" if WINDOWS else "host"

LIBRARY = """import part.{sum}
export extern "C" fn pick(data: []u8, index: usize) -> u8 { return data[index] }
export extern "C" fn both(a: u8, b: u8) -> u8 { return sum(a, b) }
"""
PART = "module part\nexport fn sum(a: u8, b: u8) -> u8 {\n    return a + b\n}\n"
HOST = """#include "module.h"
#include <stdio.h>
#include <string.h>
static void take(const char *report) { fprintf(stderr, "host took <%s>\\n", report); }
int main(void) {
    const uint8_t bytes[2] = {1, 2};
    bytes_on_trap(take);
    BEFORE
    fputs("before ", stdout); fflush(stdout);
    fputs("buffered ", stdout);
    return pick(bytes, 2, 7);
}
"""
# macOS has pthread mutexes and condition variables but no pthread_barrier_t.
# Each host needs only one rendezvous before the first trap ends the process.
RENDEZVOUS = """#include "module.h"
#include <pthread.h>
#include <stdio.h>
#include <unistd.h>
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t ready = PTHREAD_COND_INITIALIZER;
static int arrived;
static void wait_for_all(int count) {
    if (pthread_mutex_lock(&lock)) _exit(4);
    if (++arrived == count && pthread_cond_broadcast(&ready)) _exit(4);
    while (arrived < count)
        if (pthread_cond_wait(&ready, &lock)) _exit(4);
    if (pthread_mutex_unlock(&lock)) _exit(4);
}
"""
if WINDOWS:
    RENDEZVOUS = """#include "module.h"
#include <windows.h>
#include <stdio.h>
#include <io.h>
#include <process.h>
static volatile LONG arrived;
static void wait_for_all(int count) {
    InterlockedIncrement(&arrived);
    while (InterlockedCompareExchange(&arrived, 0, 0) < count) Sleep(1);
}
"""

THREADS = RENDEZVOUS + """
static void take(const char *report) {
    char line[200];
    int size = snprintf(line, sizeof line, "%s\\n", report);
#ifdef _WIN32
    if (_write(2, line, size) != size) _exit(3);
#else
    if (write(2, line, size) != size) _exit(3);
#endif
}
#ifdef _WIN32
static DWORD WINAPI run(void *unused) { (void)unused; wait_for_all(8); both(200, 100); return 0; }
int main(void) {
    HANDLE threads[8];
    bytes_on_trap(take);
    for (int i = 0; i < 8; i++) if (!(threads[i] = CreateThread(NULL, 0, run, NULL, 0, NULL))) return 4;
    WaitForMultipleObjects(8, threads, TRUE, INFINITE);
    return 0;
}
#else
static void *run(void *unused) { (void)unused; wait_for_all(8); both(200, 100); return 0; }
int main(void) {
    pthread_t threads[8];
    bytes_on_trap(take);
    for (int i = 0; i < 8; i++) if (pthread_create(&threads[i], 0, run, 0)) return 4;
    for (int i = 0; i < 8; i++) pthread_join(threads[i], 0);
    return 0;
}
#endif
"""


@unittest.skipUnless(shutil.which("clang"), "clang is not installed")
class LibraryTrapReportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        (self.folder / "bytes.crk").write_text(LIBRARY)
        (self.folder / "part.crk").write_text(PART)

    def crank(self, *arguments):
        return subprocess.run([sys.executable, str(ROOT / "crank.py"), "build", *arguments],
                              cwd=self.folder, capture_output=True, text=True, timeout=120)

    def library(self, *arguments):
        built = self.crank(str(self.folder / "bytes.crk"), *arguments, "-o", "out")
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)

    def run_host(self, text):
        (self.folder / "host.c").write_text(text)
        subprocess.run(["clang", "-std=gnu11", "-Wall", "-Werror", "-Wno-unused",
                        *([] if WINDOWS else ["-pthread"]), "-Iout", "host.c", "out/module.c", "-o", HOST_EXE],
                       cwd=self.folder, check=True, timeout=120)
        return subprocess.run([str(self.folder / HOST_EXE)], capture_output=True, text=True, timeout=60)

    def test_release_names_code_message_and_relative_position(self):
        self.library("--emit", "c", "--release")
        run = self.run_host(HOST.replace("bytes_on_trap(take);", "(void)take;").replace("BEFORE", ""))
        self.assertIn(run.returncode, TRAP_CODES)
        self.assertEqual((run.stdout, run.stderr), ("before ", "bytes.crk:2:72: error[R004]: Index 7 is outside 0..1\n"))
        run = self.run_host(HOST.replace("bytes_on_trap(take);", "(void)take;").replace("BEFORE", "both(200, 100);"))
        self.assertRegex(run.stderr, r"\Apart\.crk:3:\d+: error\[R002\]: .+\n\Z")
        self.assertNotIn(str(self.folder), (self.folder / "out/module.c").read_text())

    def test_host_takes_the_report_and_the_process_ends(self):
        for mode in ((), ("--release",)):
            with self.subTest(mode=mode):
                self.library("--emit", "c", *mode)
                run = self.run_host(HOST.replace("BEFORE", ""))
                self.assertIn(run.returncode, TRAP_CODES)
                self.assertEqual(run.stdout, "before ")
                self.assertRegex(run.stderr, r"\Ahost took <.*bytes\.crk:2:72: error\[R004\]: Index 7 is outside 0\.\.1>\n\Z")

    def test_null_hook_restores_stderr(self):
        self.library("--emit", "c", "--release")
        run = self.run_host(HOST.replace("BEFORE", "bytes_on_trap(0);"))
        self.assertTrue(run.stderr.startswith("bytes.crk:2:72: error[R004]"), run.stderr)

    def test_trap_inside_the_hook_ends_the_process(self):
        self.library("--emit", "c", "--release")
        run = self.run_host(HOST.replace("BEFORE", "").replace('fprintf(stderr, "host took <%s>\\n", report);',
                                                               "(void)report; both(200, 100);"))
        self.assertIn(run.returncode, TRAP_CODES)
        self.assertRegex(run.stderr, r"\Apart\.crk:3:\d+: error\[R002\]: .+\n\Z")

    def test_threads_that_trap_together(self):
        self.library("--emit", "c", "--release")
        for _ in range(20):
            run = self.run_host(THREADS) if not (self.folder / HOST_EXE).exists() else subprocess.run(
                [str(self.folder / HOST_EXE)], capture_output=True, text=True, timeout=60)
            self.assertIn(run.returncode, TRAP_CODES)
            lines = run.stderr.splitlines()
            self.assertTrue(1 <= len(lines) <= 8, run.stderr)
            for line in lines: self.assertRegex(line, r"\Apart\.crk:3:\d+: error\[R002\]: ")

    def test_report_waits_for_no_stdio_lock(self):
        self.library("--emit", "c", "--release")
        held = RENDEZVOUS + """
#ifdef _WIN32
static void take(const char *report) { (void)report; if (_write(2, "taken\\n", 6) != 6) _exit(3); }
static DWORD WINAPI hold(void *unused) {
    (void)unused;
    _lock_file(stdout); _lock_file(stderr); wait_for_all(2);
    Sleep(INFINITE);
    return 0;
}
int main(void) {
    bytes_on_trap(HOOK);
    if (!CreateThread(NULL, 0, hold, NULL, 0, NULL)) return 4;
#else
static void take(const char *report) { (void)report; if (write(2, "taken\\n", 6) != 6) _exit(3); }
static void *hold(void *unused) {
    flockfile(stdout); flockfile(stderr); wait_for_all(2);
    for (;;) pause();
    return unused;
}
int main(void) {
    pthread_t thread;
    bytes_on_trap(HOOK);
    if (pthread_create(&thread, 0, hold, 0)) return 4;
#endif
    wait_for_all(2);
    return both(200, 100);
}
"""
        for hook, expected in (("take", r"\Ataken\n\Z"), ("0", r"\Apart\.crk:3:\d+: error\[R002\]: .+\n\Z")):
            with self.subTest(hook=hook):
                run = self.run_host(held.replace("(HOOK)", f"({hook})").replace(
                    "static void take", "__attribute__((unused)) static void take"))
                self.assertIn(run.returncode, TRAP_CODES)
                self.assertRegex(run.stderr, expected)

    def test_a_full_pipe_does_not_keep_the_process(self):
        self.library("--emit", "c", "--release")
        run = self.run_host("""#include "module.h"
#include <stdio.h>
#ifdef _WIN32
#include <io.h>
#include <fcntl.h>
#else
#include <unistd.h>
#endif
int main(void) {
    int ends[2];
    static char block[4096];
#ifdef _WIN32
    if (_pipe(ends, 65536, _O_BINARY) || _dup2(ends[1], 1)) return 1;
    #define write _write
#else
    if (pipe(ends) || dup2(ends[1], 1) != 1) return 1;
#endif
    setvbuf(stdout, 0, _IOFBF, sizeof block);
    for (int i = 0; i < 16; i++) if (write(1, block, sizeof block) != sizeof block) return 2;
    fputs("no room", stdout);
    return both(200, 100);
}
""")
        self.assertIn(run.returncode, TRAP_CODES)
        self.assertIn("error[R002]", run.stderr)

    def test_the_hook_may_flush(self):
        self.library("--emit", "c", "--release")
        run = self.run_host(HOST.replace("BEFORE", "").replace("fprintf(stderr, ", "printf(").replace(
            'report); }', 'report); fflush(stdout); }'))
        self.assertEqual(run.stdout, "before buffered host took <bytes.crk:2:72: error[R004]: Index 7 is outside 0..1>\n")

    def test_collection_files_keep_their_collection(self):
        for name in ("one", "two"):
            (self.folder / name).mkdir()
            (self.folder / name / "util.crk").write_text(
                f"module util\nexport fn {name}_sum(a: u8, b: u8) -> u8 {{ return a + b }}\n")
        (self.folder / "root").mkdir()
        (self.folder / "root/bytes.crk").write_text(
            'import "one:util" as first\nimport "two:util" as second\n'
            'export extern "C" fn pick(data: []u8, index: usize) -> u8 { return first.one_sum(data[index], 1) }\n'
            'export extern "C" fn both(a: u8, b: u8) -> u8 { return second.two_sum(a, b) }\n')
        built = self.crank("root/bytes.crk", "--emit", "c", "--release", "--collection", "one=" + str(self.folder / "one"),
                           "--collection", "two=" + str(self.folder / "two"), "-o", "out")
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        run = self.run_host(HOST.replace("BEFORE", "bytes_on_trap(0); both(200, 100);"))
        self.assertRegex(run.stderr, r"\Atwo:util\.crk:2:\d+: error\[R002\]: ")
        text = (self.folder / "out/module.c").read_text()
        self.assertIn('"one:util.crk:2:', text)
        self.assertNotIn(str(self.folder), text)

    @unittest.skipIf(WINDOWS, "Windows filenames cannot contain newlines or control bytes")
    def test_a_report_is_one_whole_line_for_any_path(self):
        # Each control byte expands to four printable bytes. The uncut report
        # still exceeds 1000 bytes while the real path fits macOS PATH_MAX.
        deep = self.folder / "a\nb" / ("\x01" * 70)
        for _ in range(4): deep /= "d" * 180
        deep.mkdir(parents=True)
        (deep / "bytes.crk").write_text(LIBRARY)
        (deep / "part.crk").write_text(PART)
        built = self.crank(str(deep / "bytes.crk"), "--emit", "c", "-o", "out")
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        run = self.run_host(HOST.replace("BEFORE", "bytes_on_trap(0);"))
        tail = str(deep / "bytes.crk")[-697:]
        self.assertEqual(len(tail.encode()), 697)
        self.assertEqual(run.stderr, f"...{tail}:2:72: error[R004]: Index 7 is outside 0..1\n")
        short = self.folder / "a\nb"
        (short / "bytes.crk").write_text(LIBRARY)
        (short / "part.crk").write_text(PART)
        built = self.crank(str(short / "bytes.crk"), "--emit", "c", "-o", "out")
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        run = self.run_host(HOST.replace("BEFORE", "bytes_on_trap(0);"))
        self.assertRegex(run.stderr, r"\A/.*/a\\nb/bytes\.crk:2:72: error\[R004\]: [^\n]*\n\Z")

    def write_reentry_library(self):
        (self.folder / "bytes.crk").write_text(
            'extern "C" fn host_calls_back() -> i32;\n'
            'export extern "C" fn outer() -> i32 { unsafe { return host_calls_back() } }\n'
            'export extern "C" fn inner() -> i32 { return 1 }\n')

    @unittest.skipUnless(shutil.which("llvm-objdump"), "LLVM objdump required")
    def test_foreign_import_uses_target_symbol_prefix(self):
        # Compile just the emitted declarations to avoid needing target SDKs.
        from crank_lang.frontend.c_interop import import_declarations
        from tools.checks.conformance import checked
        self.write_reentry_library()
        ir = checked(self.folder / "bytes.crk")
        declarations = import_declarations(ir.foreign_functions.values())
        source = ("#include <stdint.h>\n" + declarations
                  + "int invoke(void) { return uni_import_host_calls_back(); }\n")
        for target, prefix in (("arm64-apple-macos11", "_"), ("x86_64-apple-macos11", "_"),
                               ("x86_64-unknown-linux-gnu", "")):
            with self.subTest(target=target):
                subprocess.run(["clang", "--target=" + target, "-ffreestanding", "-c", "-x", "c", "-",
                                "-o", "import.o"], input=source, cwd=self.folder, text=True, check=True, timeout=30)
                symbols = subprocess.run(["llvm-objdump", "--syms", "import.o"], cwd=self.folder, text=True,
                                         capture_output=True, check=True, timeout=30).stdout
                unresolved = {line.split()[-1] for line in symbols.splitlines() if "*UND*" in line}
                self.assertEqual(unresolved, {prefix + "host_calls_back"})

    def test_export_called_during_a_foreign_call(self):
        self.write_reentry_library()
        self.library("--emit", "c", "--release")
        run = self.run_host('#include "module.h"\nint host_calls_back(void) { return inner(); }\nint main(void) { return outer(); }\n')
        self.assertIn(run.returncode, TRAP_CODES)
        self.assertRegex(run.stderr, r"\Abytes\.crk:3:\d+: error\[R013\]: A C export was called during a foreign call of the same thread\n\Z")

    def test_header_and_names(self):
        self.library("--emit", "c", "--release", "--library-name", "mine")
        self.assertIn("void mine_on_trap(void (*hook)(const char *report));", (self.folder / "out/module.h").read_text())
        (self.folder / "bytes.crk").write_text('export extern "C" fn bytes_on_trap() { }\n')
        refused = self.crank("bytes.crk", "--emit", "c", "-o", "other")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("E325", refused.stdout + refused.stderr)

    def test_release_executable_and_wasm_stay_silent(self):
        self.library("--target", "wasm", "--release")
        text = (self.folder / "out/module.c").read_text()
        self.assertNotIn("bytes.crk", text)
        self.assertNotIn("uni_trap_end", text)
        (self.folder / "bytes.crk").write_text(LIBRARY + "fn main() { print(both(1, 2)) }\n")
        self.library("--native-artifact", "exe", "--target", "native", "--release")
        text = (self.folder / "out/module.c").read_text()
        self.assertNotIn("bytes.crk", text)
        self.assertNotIn("uni_trap_end", text)


if __name__ == "__main__":
    unittest.main()
