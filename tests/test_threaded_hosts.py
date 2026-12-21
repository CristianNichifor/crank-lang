"""A C host may call a Crank library from several threads at once."""
import json
import platform
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"
HOST_HEADERS = ROOT / "tools/checks/native_team"
EXE = ".exe" if WINDOWS else ""
HOST_LIBS = ["-fuse-ld=lld"] if WINDOWS else ["-lm", "-lpthread"]
THREADS = (2, 8, 32)
COMPILERS = [name for name in ("gcc", "clang") if shutil.which(name)]
SANITIZERS = {"plain": ["-O2"], "thread": ["-O1", "-g", "-fsanitize=thread"],
              "address": ["-O1", "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=all"]}
if WINDOWS:
    # Use the same MSVC ABI as the Crank DLL. The POSIX builds below also
    # exercise GCC, TSan and the combined ASan/UBSan runtime.
    COMPILERS = [name for name in COMPILERS if name == "clang"]
    SANITIZERS = {"plain": ["-O2"]}
BUILDS = [(compiler, sanitizer) for compiler in COMPILERS for sanitizer in SANITIZERS]

LIBRARY = '''import "base:mem"

error Error { include mem.ArenaError, TwoOwners = "an arena of two owners", Even = "even", Third = "a third of it" }
error E { Arena, Odd, Full = "no memory left" }

fn fill(space: mut Arena, n: i32) -> Error!i64 {
    mut b = try buffer.reserve(i32, mut space, 4)
    for i in 0 as i32..4 { try buffer.push(mut b, n + i) }
    mut s: i64 = 0
    for x in b { s += x as i64 }
    return s
}
fn heap_arena(n: i32) -> Error!i64 { mut heap = system_allocator() mut space = try arena(mut heap, 1024) return try fill(mut space, n) }
fn local_arena(n: i32) -> Error!i64 {
    mut backing = [256]u8 { repeat 0 }
    mut space = try arena_from_slice(mut backing)
    return try fill(mut space, n)
}
fn nested(n: i32) -> Error!void {
    mut heap = system_allocator()
    if n == 0 { return }
    mut space = try arena(mut heap, 64)
    try nested(n - 1)
    if arena_remaining(mut space) != 64 { fail Error.TwoOwners }
}
// Not a tail call, so the error travels through the internal result of each level.
fn check(n: i32) -> E!i32 {
    if n % 7 == 3 { fail E.Odd }
    if n <= 0 { return 0 }
    return 1 + try check(n - 7)
}

export extern "C" fn job(n: i32) -> E!i64 {
    let a = heap_arena(n) catch |_e| { fail E.Arena }
    let b = local_arena(n) catch |_e| { fail E.Arena }
    let _ = try check(n)
    return a + b
}
export extern "C" fn text(n: i32) -> i32 {
    let length = spoken(n) catch |e| { return error_message(e).len as i32 }
    return length
}
fn spoken(n: i32) -> Error!i32 {
    if n % 2 == 0 { fail Error.Even }
    if n % 3 == 0 { fail Error.Third }
    if n > 1000 { return 1 + try spoken(n - 6) }
    return 0
}
export extern "C" fn arenas(n: i32) -> E!void { nested(n) catch |_e| { fail E.Full } }
export extern "C" fn take(bytes: usize) -> E!u64 {
    mut heap = system_allocator()
    let b = buffer(u8, mut heap, bytes) catch |_e| { fail E.Full }
    return b.len as u64
}
export extern "C" fn token() -> u64 { return identity_token() }
export extern "C" fn alive() -> u64 { return live_allocations() as u64 }
'''

HOST = r'''
#include "host_threads.h"
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include "module.h"
#ifndef LIMIT
#define LIMIT 0
#endif
static int threads, rounds;
static atomic_int bad;
static _Atomic uint64_t tokens;
static void *work(void *argument) {
    int i = (int)(size_t)argument;
    for (int k = 0; k < rounds; k++) {
        int n = 20 + (k + i) % 100;
        int64_t sum = -1;
        int code = job(n, &sum);
        if (n % 7 == 3 ? code != lib_E_Odd || sum != -1 : code || sum != 2 * (4LL * n + 6)) bad++;
        int said = 1003 + (k + i) % 3;
        if (text(said) != (said % 2 == 0 ? 4 : said % 3 == 0 ? 13 : 1)) bad++;
        tokens += token();
#if LIMIT
        /* The limit has room for what all threads hold at once: a request that is
           too large must be refused, and must not refuse the others. */
        uint64_t length = 7;
        if (i % 2 ? take(LIMIT + 16, &length) != lib_E_Full || length != 7 : take(4096, &length) || length != 4096) bad++;
#endif
        (void)alive();
    }
    return 0;
}
int main(int count, char **arguments) {
    threads = atoi(arguments[1]); rounds = atoi(arguments[2]); (void)count;
    host_thread *thread = malloc(sizeof(host_thread) * (size_t)threads);
    for (int i = 0; i < threads; i++) host_start(&thread[i], work, (void *)(size_t)i);
    for (int i = 0; i < threads; i++) host_join(thread[i]);
    free(thread);
    uint64_t n = (uint64_t)threads * (uint64_t)rounds;
    if (tokens != n * (n + 1) / 2) bad++;
#if LIMIT
    /* Nothing is still reserved, so the whole limit is free again. */
    uint64_t length;
    if (take(LIMIT, &length) || length != LIMIT) bad++;
#endif
    if (arenas(200) || arenas(257) != lib_E_Full || arenas(200)) bad++;
    printf("bad %d live %llu\n", (int)bad, (unsigned long long)alive());
    return bad || alive();
}
'''

TASKS = '''import "base:mem"
pub error Error { include mem.ArenaError, include mem.Error }
fn part(n: i64) -> Error!i64 {
    mut heap = system_allocator()
    mut sum: i64 = 0
    for k in 0 as i64..200 {
        mut space = try arena(mut heap, 512)
        mut b = try buffer.reserve(i64, mut space, 4)
        try buffer.push(mut b, n + k)
        sum += b[0]
    }
    return sum
}
// Runs on the pool: it uses the system heap alone.
fn pooled(n: i64) -> Error!i64 {
    mut heap = system_allocator()
    mut sum: i64 = 0
    for k in 0 as i64..200 {
        mut b = try buffer(i64, mut heap, 4)
        b[1] = n + k
        sum += b[0] + b[1]
    }
    return sum
}
fn all(executor: task.Executor) -> Error!i64 {
    mut sum: i64 = 0
    for round in 0 as i64..50 {
        try task_scope s = task.scope(executor, task.Policy.join_all) {
            let a = try spawn s, part(round)
            let b = try spawn s, pooled(1)
            let c = try spawn s, pooled(2)
            let d = try spawn s, part(3)
            sum += try task.join(move a)
            sum += try task.join(move b)
            sum += try task.join(move c)
            sum += try task.join(move d)
        }
    }
    return sum
}
export extern "C" fn tasks(host: Host) -> i64 { return all(task.parallel(host)) catch -1 }
'''

TASK_HOST = r'''
#include "host_threads.h"
#include <stdio.h>
#include "module.h"
static long long sums[32];
static void *work(void *argument) { *(long long *)argument = tasks(); return 0; }
int main(void) {
    host_thread thread[32];
    for (int i = 0; i < 32; i++) host_start(&thread[i], work, &sums[i]);
    int bad = 0;
    for (int i = 0; i < 32; i++) { host_join(thread[i]); bad += sums[i] != sums[0] || sums[i] < 0; }
    printf("%lld %d\n", sums[0], bad);
    return bad;
}
'''

CLOSING_HOST = r'''
#include <dlfcn.h>
#include <stdio.h>
#include <unistd.h>
int main(int count, char **arguments) {
    (void)count;
    for (int i = 0; i < 3; i++) {
        void *library = dlopen(arguments[1], RTLD_NOW | RTLD_LOCAL);
        if (!library) return 1;
        long long (*tasks)(void) = (long long (*)(void))dlsym(library, "tasks");
        printf("%lld\n", tasks());
        if (dlclose(library)) return 1;
        usleep(20000); /* the workers of the pool run on */
        if (!dlopen(arguments[1], RTLD_NOW | RTLD_NOLOAD)) return 2; /* their code must stay */
    }
    return 0;
}
'''

WINDOWS_CLOSING_HOST = r'''
#include <windows.h>
#include <stdio.h>
int main(int count, char **arguments) {
    if (count != 2) return 1;
    for (int i = 0; i < 3; i++) {
        HMODULE library = LoadLibraryA(arguments[1]);
        if (!library) return 2;
        long long (*tasks)(void) = (long long (*)(void))GetProcAddress(library, "tasks");
        if (!tasks) return 3;
        printf("%lld\n", tasks());
        if (!FreeLibrary(library)) return 4;
        Sleep(20);
        if (GetModuleHandleA(arguments[1]) != library) return 5;
    }
    return 0;
}
'''

PRINTING = '''type Pair { a: i32, b: str }
export extern "C" fn line(n: i32) {
    let values = [3]i32 { n, n + 1, n + 2 }
    print("line", n, values, Pair { a: n, b: "pair" }, 0.5, "end", n)
}
'''
PRINTING_HOST = r'''
#include "host_threads.h"
#include "module.h"
static void *work(void *argument) {
    for (int k = 0; k < 300; k++) line((int)(size_t)argument);
    return 0;
}
int main(void) {
    host_thread thread[16];
    for (int i = 0; i < 16; i++) host_start(&thread[i], work, (void *)(size_t)i);
    for (int i = 0; i < 16; i++) host_join(thread[i]);
    return 0;
}
'''

PROVIDED = '''import "base:mem"
pub error Error { include mem.ArenaError, include mem.Error }
extern "C" allocator storage;
fn fill(n: i32) -> Error!i64 {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    mut own = try buffer.reserve(i32, mut space, 2)
    try buffer.push(mut own, n)
    unsafe {
        mut p = try native_allocator(storage)
        mut b = try buffer.reserve(i32, mut p, 40)
        for i in 0 as i32..40 { try buffer.push(mut b, n + i) }
        return (b[39] + own[0]) as i64
    }
}
export extern "C" fn provided(n: i32) -> i64 { return fill(n) catch -1 }
export extern "C" fn alive() -> u64 { return live_allocations() as u64 }
'''

PROVIDER = r'''
#include <stdlib.h>
#include "uni_allocator_provider.h"
static int32_t open_storage(void **state) { *state = malloc(1); return 0; }
#ifdef _WIN32
#include <malloc.h>
static void *take(void *state, size_t bytes, size_t alignment) { (void)state; return _aligned_malloc(bytes, alignment); }
static void give(void *state, void *base, size_t bytes, size_t alignment) { (void)state; (void)bytes; (void)alignment; _aligned_free(base); }
#else
static void *take(void *state, size_t bytes, size_t alignment) { (void)state; return aligned_alloc(alignment, bytes); }
static void give(void *state, void *base, size_t bytes, size_t alignment) { (void)state; (void)bytes; (void)alignment; free(base); }
#endif
static void close_storage(void *state) { free(state); }
const uni_allocator_provider_v1 storage = {1, sizeof(uni_allocator_provider_v1), open_storage, take, give, close_storage};
'''

PROVIDED_HOST = r'''
#include "host_threads.h"
#include <stdatomic.h>
#include <stdio.h>
#include "module.h"
static atomic_int bad;
static void *work(void *argument) {
    int n = (int)(size_t)argument;
    for (int k = 0; k < 300; k++) if (provided(n) != 2LL * n + 39) bad++;
    return 0;
}
int main(void) {
    host_thread thread[8];
    for (int i = 0; i < 8; i++) host_start(&thread[i], work, (void *)(size_t)i);
    for (int i = 0; i < 8; i++) host_join(thread[i]);
    printf("bad %d live %llu\n", (int)bad, (unsigned long long)alive());
    return bad || alive();
}
'''

FREESTANDING = '''import "base:mem"
pub error Error { include mem.ArenaError, include mem.Error, Odd = "odd" }
fn check(n: i32) -> Error!i32 {
    if n % 2 == 1 { fail Error.Odd }
    if n <= 0 { return 0 }
    return 1 + try check(n - 2)
}
fn carve(base: usize, bytes: usize, n: i32) -> Error!usize {
    let half = try check(n)
    unsafe {
        mut space = try arena_from_address(base, bytes)
        mut b = try buffer.reserve(i32, mut space, 4)
        try buffer.push(mut b, half)
        return arena_remaining(mut space) + b[0] as usize
    }
}
export extern "C" fn region(base: usize, bytes: usize, n: i32) -> usize {
    return carve(base, bytes, n) catch 1
}
'''

FREESTANDING_HOST = r'''
#include "host_threads.h"
#include <stdatomic.h>
#include <stdio.h>
#include "module.h"
static atomic_int bad;
static void *work(void *argument) {
    (void)argument;
    _Alignas(16) unsigned char memory[256];
    for (int k = 0; k < 2000; k++) {
        if (region((size_t)memory, sizeof memory, k % 50) != (k % 2 ? 1 : 224 + (size_t)(k % 50) / 2)) bad++;
    }
    return 0;
}
int main(void) {
    host_thread thread[32];
    for (int i = 0; i < 32; i++) host_start(&thread[i], work, 0);
    for (int i = 0; i < 32; i++) host_join(thread[i]);
    printf("bad %d\n", (int)bad);
    return bad;
}
'''


# NAME is a library; several with different options are in one program.
MIXED = '''import "base:mem"

error Error { include mem.ArenaError, include task.Error, From = "from NAME" }
error E { Full = "no memory left", Odd }
fn filled(n: i32) -> Error!i64 {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    mut b = try buffer.reserve(i32, mut space, 4)
    try buffer.push(mut b, n)
    return b[0] as i64
}
fn spoken(n: i32) -> Error!i32 {
    if n == 0 { fail Error.From }
    return 1 + try spoken(n - 1)
}
fn pooled(n: i64) -> Error!i64 {
    mut heap = system_allocator()
    mut sum: i64 = 0
    for k in 0 as i64..40 { mut b = try buffer(i64, mut heap, 4) b[1] = n + k sum += b[0] + b[1] }
    return sum
}
fn both(executor: task.Executor, n: i64) -> Error!i64 {
    mut sum: i64 = 0
    try task_scope s = task.scope(executor, task.Policy.join_all) {
        let a = try spawn s, pooled(n)
        let b = try spawn s, pooled(n)
        sum = try task.join(move a) + try task.join(move b)
    }
    return sum
}
export extern "C" fn NAME_job(n: i32) -> E!i64 {
    let first = filled(n) catch |_e| { fail E.Full }
    let length = spoken(n % 5) catch |e| { return first + error_message(e).len as i64 }
    if length > 0 { fail E.Odd }
    return 0
}
export extern "C" fn NAME_tasks(host: Host, n: i64) -> i64 { return both(task.parallel(host), n) catch -1 }
export extern "C" fn NAME_take(bytes: usize) -> E!u64 {
    mut heap = system_allocator()
    let b = buffer(u8, mut heap, bytes) catch |_e| { fail E.Full }
    return b.len as u64
}
export extern "C" fn NAME_alive() -> u64 { return live_allocations() as u64 }
'''

MIXED_HOST = r'''
#include "host_threads.h"
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#define LIBRARIES(X) HOSTED
static atomic_int bad;
static int rounds;
#define WORK(name, large, threads) \
    static void *name##_work(void *unused) { \
        for (int k = 0; k < rounds; k++) { \
            int64_t sum = -1; uint64_t length = 0; \
            if (name##_job(k, &sum) || sum != k + 5 + (int)sizeof #name - 1) bad++; \
            if (k % 8 == 0 && name##_tasks(k) != 2 * (40LL * k + 780)) bad++; \
            if ((name##_take(1 << 20, &length) == 0) != large) bad++; \
        } \
        return unused; \
    }
#define START(name, large, threads) for (int i = 0; i < threads; i++) host_start(&thread[count++], name##_work, 0);
#define LIVE(name, large, threads) if (name##_alive()) bad++;
LIBRARIES(WORK)
int main(int argc, char **argv) {
    host_thread thread[32]; int count = 0;
    rounds = atoi(argv[1]); (void)argc;
    LIBRARIES(START)
    for (int i = 0; i < count; i++) host_join(thread[i]);
    LIBRARIES(LIVE)
    printf("bad %d\n", (int)bad);
    return bad;
}
'''
MIXED_OPTIONS = {"plain": ("--release",), "limited": ("--release", "--memory-limit", "65536"),
                 "threaded": ("--release", "--threads", "4"), "debug": ()}


def run(*command, timeout=240):
    done = subprocess.run([str(part) for part in command], capture_output=True, text=True, timeout=timeout)
    if done.returncode:
        raise AssertionError(f"{' '.join(map(str, command))}: {done.returncode}\n{done.stdout}{done.stderr}"[:6000])
    return done.stdout


def shared_library(output, folder, symbols):
    """Link the built library, including several different DLLs in one process."""
    if not WINDOWS:
        return output / "module.so"
    # COFF builds deliberately omit the import library. Give each image a
    # distinct loader name and generate just the imports this host uses.
    dll = folder / (output.name + ".dll")
    shutil.copyfile(output / "module.so", dll)
    definition = dll.with_suffix(".def")
    definition.write_text(f"LIBRARY {dll.name}\nEXPORTS\n" + "\n".join(symbols) + "\n")
    library = dll.with_suffix(".lib")
    machine = "arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "x64"
    run("lld-link", "/lib", f"/machine:{machine}", f"/def:{definition}", f"/out:{library}")
    return library


class ThreadedHosts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if "clang" not in COMPILERS: raise unittest.SkipTest("Clang required")
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.root = Path(cls.temporary.name)

    def build(self, name, source, *options):
        entry, output = self.root / f"{name}.crk", self.root / name
        entry.write_text(source)
        run(sys.executable, ROOT / "crank.py", "build", entry, "--target", "native", "--library-name", "lib", "-o", output, *options)
        return output

    def host(self, output, text, compiler, sanitizer, *flags, objects=None):
        """The host program, with the library compiled from module.c so that a sanitizer sees it."""
        host, program = output / "host.c", output / f"host-{compiler}-{sanitizer}{EXE}"
        host.write_text(text)
        run(compiler, "-std=gnu11", *SANITIZERS[sanitizer], *flags, "-I", HOST_HEADERS, "-I", output, host,
            *([output / "module.c"] if objects is None else objects), *HOST_LIBS, "-o", program)
        return program

    def test_calls_from_many_threads_keep_their_results(self):
        for name, options, limit in (("debug", (), 0), ("release", ("--release",), 0),
                                     ("limited", ("--release", "--memory-limit", "1048576"), 1 << 20)):
            output = self.build(name, LIBRARY, *options)
            for compiler, sanitizer in BUILDS:
                if name == "debug" and sanitizer == "address": continue
                program = self.host(output, HOST, compiler, sanitizer, f"-DLIMIT={limit}")
                for threads in THREADS:
                    rounds = 4000 // threads if sanitizer != "plain" else 1000
                    self.assertEqual(run(program, threads, rounds), "bad 0 live 0\n", (name, threads))

    def test_shared_and_static_library_calls_keep_their_results(self):
        output = self.build("shared", LIBRARY, "--release")
        library = shared_library(output, output, ["job", "text", "token", "alive", "arenas"])
        flags = [] if WINDOWS else [f"-Wl,-rpath,{output}"]
        self.assertEqual(run(self.host(output, HOST, "clang", "plain", *flags,
                                       objects=[library]), 32, 2000), "bad 0 live 0\n")
        run("clang", "-std=c11", "-O2", "-c", output / "module.c", "-o", output / "module.o")
        run("llvm-ar" if WINDOWS else "ar", "rcs", output / "libmodule.a", output / "module.o")
        self.assertEqual(run(self.host(output, HOST, "clang", "plain", objects=[output / "libmodule.a"]), 32, 2000),
                         "bad 0 live 0\n")

    def test_libraries_of_different_options_in_one_program(self):
        outputs = {name: self.build("mixed-" + name, MIXED.replace("NAME", name), *options, "--library-name", name)
                   for name, options in MIXED_OPTIONS.items()}
        # The output of an executable build has the plain runtime and a main: one thread at a time may enter it.
        alone = MIXED.replace("NAME", "alone") + "fn main() { print(alone_tasks(1)) }\n"
        outputs["alone"] = self.build("mixed-alone", alone, "--release", "--native-artifact", "exe", "--library-name", "alone")
        flags = {"threaded": ["-DUNI_THREADS=4"], "alone": ["-Dmain=alone_main"]}
        folder = self.root / "mixed"
        folder.mkdir()

        def host(names):
            uses = " ".join(f"X({name}, {int(name != 'limited')}, {1 if name == 'alone' else 4})" for name in names)
            return ("".join(f'#include "{outputs[name] / "module.h"}"\n' for name in names)
                    + MIXED_HOST.replace("HOSTED", uses))

        for compiler, sanitizer in BUILDS:
            objects = []
            for name, output in outputs.items():
                objects.append(output / f"{compiler}-{sanitizer}.o")
                run(compiler, "-std=gnu11", *SANITIZERS[sanitizer], *flags.get(name, []), "-c", output / "module.c", "-o", objects[-1])
                if name != "alone" and sanitizer == "plain":
                    shared = [line for line in run("llvm-nm" if WINDOWS else "nm", "-g", objects[-1]).splitlines()
                              if " U " not in line and "uni_" in line]
                    self.assertEqual(shared, [], f"{name} shares runtime symbols with other libraries")
            program = self.host(folder, host(outputs), compiler, sanitizer, objects=objects)
            self.assertEqual(run(program, 2000 if sanitizer == "plain" else 100), "bad 0\n", (compiler, sanitizer))
        libraries = [shared_library(outputs[name], folder, [f"{name}_{symbol}" for symbol in ("job", "tasks", "take", "alive")])
                     for name in MIXED_OPTIONS]
        program = self.host(folder, host(MIXED_OPTIONS), "clang", "plain", objects=libraries)
        self.assertEqual(run(program, 2000), "bad 0\n")

    def test_tasks_with_their_own_arenas(self):
        for name, options in (("sequential", ()), ("threads", ("--threads", "4"))):
            output = self.build("tasks-" + name, TASKS, "--release", *options)
            flags = ("-DUNI_THREADS=4",) if options else ()
            for compiler, sanitizer in BUILDS:
                self.assertEqual(run(self.host(output, TASK_HOST, compiler, sanitizer, *flags)), "4285000 0\n")

    def test_a_threads_program_without_exports(self):
        source = TASKS.replace('export extern "C" fn', "fn") + "fn main(host: Host) { print(tasks(move host)) }\n"
        output = self.build("program", source, "--release", "--threads", "4")
        self.assertIn("uni_task_group(u_", (output / "module.c").read_text())
        for sanitizer in SANITIZERS:
            program = output / ("program-" + sanitizer + EXE)
            run("clang", "-std=gnu11", *SANITIZERS[sanitizer], "-DUNI_THREADS=4", output / "module.c", *HOST_LIBS, "-o", program)
            self.assertEqual(run(program), "4285000\n")

    def test_native_providers_of_several_threads(self):
        provider, header = self.root / "provider.c", ROOT / "runtime/c"
        provider.write_text(PROVIDER)
        if WINDOWS:
            # --foreign-object requires ELF. Link the same allocator with
            # emitted C on Windows, where the target uses COFF.
            output = self.build("provided", PROVIDED, "--release", "--emit", "c")
        else:
            run("clang", "-std=gnu11", "-fPIC", "-I", header, "-c", provider, "-o", self.root / "provider.o")
            output = self.build("provided", PROVIDED, "--release", "--foreign-object", self.root / "provider.o")
        for compiler, sanitizer in BUILDS:
            program = self.host(output, PROVIDED_HOST, compiler, sanitizer, "-I", header,
                                objects=[output / "module.c", provider])
            self.assertEqual(run(program), "bad 0 live 0\n")

    def worn(self, output):
        """module.c with three generations to a slot."""
        source, limit = (output / "module.c").read_text(), "#define UNI_ARENA_GENERATION_MAX 0x7fffffU\n"
        self.assertEqual(source.count(limit), 1)
        (output / "worn.c").write_text(source.replace(limit, "#define UNI_ARENA_GENERATION_MAX 3U\n"))
        return output / "worn.c"

    def test_a_slot_outlives_its_generations(self):
        output = self.build("worn", LIBRARY, "--release")
        for sanitizer in SANITIZERS:
            program = self.host(output, HOST, "clang", sanitizer, objects=[self.worn(output)])
            self.assertEqual(run(program, 8, 1000), "bad 0 live 0\n", sanitizer)

    def test_host_team_public_api_works_across_translation_units(self):
        probe = ROOT / "tools/checks/native_team"
        output = self.build("public-team", (probe / "job.crk").read_text(), "--release")
        self.assertNotIn("crank_team", (output / "module.c").read_text())
        self.assertNotIn("crank_team", (output / "module.h").read_text())
        implementation = output / "implementation.c"
        implementation.write_text('#define CRANK_TEAM_IMPLEMENTATION\n#include "crank_team.h"\n')
        for cc in COMPILERS:
            with self.subTest(cc=cc):
                program = output / ("host" + EXE)
                flags = HOST_LIBS if WINDOWS else ["-pthread", f"-Wl,-rpath,{output}"]
                run(cc, "-std=c11", "-O2", "-DNDEBUG", "-Wall", "-Wextra", "-Werror",
                    *flags, "-I", ROOT / "runtime/c", "-I", output,
                    implementation, probe / "example.c", shared_library(output, output, ["evaluate"]), "-o", program)
                self.assertEqual(run(program, timeout=30), "54\n")

    def test_scoped_host_team_joins_cancelled_and_outstanding_exports(self):
        probe = ROOT / "tools/checks/native_team"
        output = self.build("team", (probe / "job.crk").read_text(), "--release")
        host = (probe / "check.c").read_text()
        for sanitizer in SANITIZERS:
            with self.subTest(sanitizer=sanitizer):
                program = self.host(output, host, "clang", sanitizer, "-I", ROOT / "runtime/c")
                self.assertEqual(run(program, timeout=60), "joined\n")

    def test_a_library_with_a_task_pool_can_be_closed(self):
        output = self.build("closed", TASKS, "--release", "--threads", "4")
        text = WINDOWS_CLOSING_HOST if WINDOWS else CLOSING_HOST
        program = self.host(output, text, "clang", "plain", objects=[] if WINDOWS else ["-ldl"])
        self.assertEqual(run(program, output / "module.so"), "4285000\n" * 3)

    def test_one_print_comes_out_whole(self):
        output = self.build("printing", PRINTING, "--release")
        expected = sorted(f"line {n} [{n}, {n + 1}, {n + 2}] Pair {{a: {n}, b: pair}} 0.5 end {n}" for n in range(16)) * 300
        for compiler, sanitizer in BUILDS:
            lines = run(self.host(output, PRINTING_HOST, compiler, sanitizer)).splitlines()
            self.assertEqual(sorted(lines), sorted(expected), (compiler, sanitizer))

    def test_freestanding_object(self):
        output = self.build("freestanding", FREESTANDING, "--release", "--profile", "freestanding")
        undefined = json.loads((output / "module.freestanding.json").read_text())["undefined_symbols"]
        self.assertFalse([name for name in undefined if "tls" in name], undefined)
        self.assertEqual(run(self.host(output, FREESTANDING_HOST, "clang", "plain", objects=[output / "module.o"])), "bad 0\n")
        self.assertEqual(run(self.host(output, FREESTANDING_HOST, "clang", "plain" if WINDOWS else "thread")), "bad 0\n")
        self.assertEqual(run(self.host(output, FREESTANDING_HOST, "clang", "plain", objects=[self.worn(output)])), "bad 0\n")


class PlainPrograms(unittest.TestCase):
    """Only a program that several threads can enter pays for it."""

    def emitted(self, source, *options):
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / "main.crk"
            entry.write_text(source)
            run(sys.executable, ROOT / "crank.py", "build", entry, "--target", "native", "-o", Path(folder) / "out", *options)
            return (Path(folder) / "out/module.c").read_text()

    def test_a_program_without_exports_keeps_the_plain_runtime(self):
        plain = (ROOT / "runtime/c/c_arena_runtime.h").read_text()
        program = LIBRARY.replace('export extern "C" fn', "fn") + "fn main() { print(job(1) catch 0, text(5)) }\n"
        self.assertIn(plain, self.emitted(program, "--release"))
        self.assertNotIn("UNI_COUNT_READ", self.emitted(program, "--release"))
        self.assertIn(plain, self.emitted(program, "--release", "--threads", "2"))
        self.assertNotIn("UNI_PRINT_LOCK", self.emitted(program, "--release", "--threads", "2"))
        # An executable alone has no host, unless C code is linked into it.
        exported = LIBRARY + "fn main() { print(text(5)) }\n"
        self.assertIn(plain, self.emitted(exported, "--release", "--native-artifact", "exe"))
        self.assertNotIn(plain, self.emitted(exported, "--release"))
        if WINDOWS:
            # MSVC links its CRT by default. Compile the externally linked
            # executable from the emitted C and exercise its public exports.
            linked = self.emitted(exported, "--release", "--emit", "c")
            self.assertNotIn(plain, linked)
            with tempfile.TemporaryDirectory() as folder:
                source, program = Path(folder) / "main.c", Path(folder) / "main.exe"
                source.write_text(linked)
                run("clang", "-std=gnu11", "-O2", source, *HOST_LIBS, "-o", program)
                self.assertEqual(run(program), "0\n")
        else:
            self.assertNotIn(plain, self.emitted(exported, "--release", "--native-artifact", "exe", "--link-library", "c"))


if __name__ == "__main__":
    unittest.main()
