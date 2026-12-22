"""WASI preview 1 (wasi_snapshot_preview1) host adapter for both Wasm backends.

With --wasi the hosted intrinsics (stdout, stdin, exit status) are served by
fd_write, fd_read and proc_exit instead of the private "env" host imports, and
the module exports _start. Files go through path_open beneath a preopened
directory (c_wasi_files_runtime.h, wasi_files.py). Builds without --wasi are untouched.
"""
from pathlib import Path

from crank_lang.backends.direct_wasm.wasm_binary import BLOCK_VOID, OP, call, const, local_get, local_set, memory_op

WASI_MODULE = "wasi_snapshot_preview1"
WASI_IMPORTS = {
    "fd_write": (("i32", "i32", "i32", "i32"), "i32"),
    "fd_read": (("i32", "i32", "i32", "i32"), "i32"),
    "proc_exit": (("i32",), None),
}
# Imported only by a program that reads the clock: id, precision, address of the u64 result.
CLOCK_IMPORT = ("clock_time_get", ("i32", "i64", "i32"), "i32")
MONOTONIC_CLOCK = 1
WALL_CLOCK = 0
# Imported only by a program that sleeps: subscriptions, events, count, address of the u32 events written.
POLL_IMPORT = ("poll_oneoff", ("i32", "i32", "i32", "i32"), "i32")
RANDOM_IMPORT = ("random_get", ("i32", "i32"), "i32")
# The private host functions that WASI calls can serve.
SERVED = frozenset({"write", "integer", "read", "write_bytes", "write_error", "monotonic_ns", "wall_ns", "sleep_ns", "args", "env",
                    "path_open", "file_read", "file_read_at", "file_write", "file_close", "file_sync", "file_modified_ns", "file_size", "file_kind", "file_truncate",
                    "dir_open", "dir_list", "dir_create", "dir_change", "dir_rename", "dir_mode", "random_fill"})


def float_output_error():
    return ValueError("E213 --wasi with --wasm-backend direct cannot print floating-point values yet; "
                      "use --wasm-backend clang, print integers or bytes, or build without --wasi")


def validate_wasi(wasi, target, profile):
    if not wasi:
        return
    if target != "wasm":
        raise ValueError("E214 --wasi requires --target wasm")
    if profile != "hosted":
        raise ValueError("E214 --wasi requires the hosted profile")


def _leb(data, at):
    value = shift = 0
    while True:
        byte = data[at]
        at += 1
        value |= (byte & 0x7f) << shift
        if not byte & 0x80:
            return value, at
        shift += 7


def wasm_imports(binary):
    """[(module, name)] of every import in a version 1 module."""
    at, found = 8, []
    while at < len(binary):
        section = binary[at]
        size, at = _leb(binary, at + 1)
        end = at + size
        if section == 2:
            count, cursor = _leb(binary, at)
            for _ in range(count):
                names = []
                for _ in range(2):
                    length, cursor = _leb(binary, cursor)
                    names.append(binary[cursor:cursor + length].decode("utf-8"))
                    cursor += length
                kind = binary[cursor]
                cursor += 1
                if kind == 0:
                    _, cursor = _leb(binary, cursor)
                elif kind == 1:
                    cursor += 1
                    flag = binary[cursor]
                    _, cursor = _leb(binary, cursor + 1)
                    if flag & 1:
                        _, cursor = _leb(binary, cursor)
                elif kind == 2:
                    flag = binary[cursor]
                    _, cursor = _leb(binary, cursor + 1)
                    if flag & 1:
                        _, cursor = _leb(binary, cursor)
                else:
                    cursor += 2
                found.append(tuple(names))
        at = end
    return found


def verify_wasi_imports(binary):
    """Reject a WASI module that still needs a private host import."""
    for module, name in wasm_imports(binary):
        if module != WASI_MODULE:
            if (module, name) == ("env", "number"):
                raise float_output_error()
            raise unsupported_import(module, name)


def unsupported_import(module, name):
    return ValueError(f"E215 --wasi module imports {module}.{name}, which no WASI host provides")


# Clang Wasm: the private host declarations are replaced by C over WASI calls.
C_WASI_WRITE = """__attribute__((import_module("wasi_snapshot_preview1"), import_name("fd_write")))
extern int uni_wasi_fd_write(int, const void *, int, uni_u32 *);
__attribute__((import_module("wasi_snapshot_preview1"), import_name("fd_read")))
extern int uni_wasi_fd_read(int, const void *, int, uni_u32 *);
__attribute__((import_module("wasi_snapshot_preview1"), import_name("proc_exit")))
extern _Noreturn void uni_wasi_proc_exit(int);
typedef struct { const void *base; uni_u32 len; } uni_wasi_iovec;
static int uni_wasi_write_all(const char *data, uni_u32 count) {
    while (count) {
        uni_wasi_iovec io = { data, count }; uni_u32 done = 0;
        if (uni_wasi_fd_write(1, &io, 1, &done) || !done) return -1;
        data += done; count -= done;
    }
    return 0;
}
static void uni_host_write(const char *data, uni_u32 count) { (void)uni_wasi_write_all(data, count); }
"""
C_WASI_INTEGER = """static void uni_host_integer(uni_i64 value, int is_unsigned) {
    char digits[24]; int at = 24; int negative = !is_unsigned && value < 0;
    uni_u64 magnitude = negative ? 0 - (uni_u64)value : (uni_u64)value;
    do { digits[--at] = (char)('0' + magnitude % 10); magnitude /= 10; } while (magnitude);
    if (negative) digits[--at] = '-';
    uni_host_write(digits + at, (uni_u32)(24 - at));
}
"""
C_WASI_IO = """static int uni_host_read(uni_u8 *data, uni_u32 capacity) {
    uni_wasi_iovec io = { data, capacity }; uni_u32 done = 0;
    if (uni_wasi_fd_read(0, &io, 1, &done)) return -1;
    return (int)done;
}
static int uni_host_write_bytes(const uni_u8 *data, uni_u32 count) {
    return uni_wasi_write_all((const char *)data, count);
}
"""
# Only for a program that can write to standard error; any other keeps its text.
C_ENV_WRITE_ERROR = """__attribute__((import_module("env"), import_name("write_error")))
extern int uni_host_write_error(const uni_u8 *, uni_u32);
"""
C_WASI_WRITE_ERROR = """static int uni_host_write_error(const uni_u8 *data, uni_u32 count) {
    while (count) {
        uni_wasi_iovec io = { data, count }; uni_u32 done = 0;
        if (uni_wasi_fd_write(2, &io, 1, &done) || !done) return -1;
        data += done; count -= done;
    }
    return 0;
}
"""
# Only for a program that reads the clock. A host without one traps: no time is better than a wrong one.
C_ENV_CLOCK = """__attribute__((import_module("env"), import_name("monotonic_ns")))
extern uni_i64 uni_host_monotonic_ns(void);
"""
C_WASI_CLOCK = """__attribute__((import_module("wasi_snapshot_preview1"), import_name("clock_time_get")))
extern int uni_wasi_clock_time_get(int, uni_i64, uni_u64 *);
static uni_i64 uni_host_monotonic_ns(void) {
    uni_u64 now = 0;
    if (uni_wasi_clock_time_get(1, 1, &now)) __builtin_trap();
    return (uni_i64)now;
}
"""
C_ENV_WALL = """__attribute__((import_module("env"), import_name("wall_ns")))
extern uni_i64 uni_host_wall_ns(void);
"""
C_WASI_WALL = """__attribute__((import_module("wasi_snapshot_preview1"), import_name("clock_time_get")))
extern int uni_wasi_wall_clock_get(int, uni_i64, uni_u64 *);
static uni_i64 uni_host_wall_ns(void) {
    uni_u64 now = 0;
    if (uni_wasi_wall_clock_get(0, 1, &now)) __builtin_trap();
    return (uni_i64)now;
}
"""
C_ENV_SLEEP = """__attribute__((import_module("env"), import_name("sleep_ns")))
extern void uni_host_sleep_ns(uni_i64);
"""
# One relative clock subscription of 48 bytes: tag 0 (clock) at 8, clock id at 16, timeout at 24,
# precision at 32, flags at 40; the event it answers with takes 32.
C_WASI_SLEEP = """__attribute__((import_module("wasi_snapshot_preview1"), import_name("poll_oneoff")))
extern int uni_wasi_poll_oneoff(const void *, void *, uni_u32, uni_u32 *);
static void uni_host_sleep_ns(uni_i64 nanos) {
    uni_u64 subscription[6] = { 0, 0, 1, (uni_u64)nanos, 0, 0 }, event[4] = { 0, 0xffff, 0, 0 }; uni_u32 count = 0;
    /* Exactly one clock event with no error. Ignore padding above the tag. */
    if (uni_wasi_poll_oneoff(subscription, event, 1, &count) || count != 1 || (event[1] & 0xffffff)) __builtin_trap();
}
"""
# WASI preview 1 errno: ACCES, PERM, NOTCAPABLE; NOSYS, NOTSUP.
_RANDOM_DENIED = (2, 63, 76)
_RANDOM_UNAVAILABLE = (52, 58)
C_ENV_RANDOM = """__attribute__((import_module("env"), import_name("random_fill")))
extern int uni_host_random_fill(uni_u8 *, uni_u32);
"""
C_WASI_RANDOM = """__attribute__((import_module("wasi_snapshot_preview1"), import_name("random_get")))
extern int uni_wasi_random_get(uni_u8 *, uni_u32);
static int uni_host_random_fill(uni_u8 *data, uni_u32 count) {
    if (count > 65536) __builtin_trap();
    if (!count) return 0;
    switch (uni_wasi_random_get(data, count)) {
    case 0: return 0;
    case 2: case 63: case 76: return -5;
    case 52: case 58: return -2;
    default: return -1;
    }
}
"""
C_WASI_START = """#ifdef __wasm__
__attribute__((export_name("_start"))) void uni_wasi_start(void) { uni_wasi_proc_exit(uni_run()); }
#endif
"""

# The env imports of c_files_runtime.h and c_dir_runtime.h that c_wasi_files_runtime.h defines.
C_ENV_FILES = """__attribute__((import_module("env"), import_name("path_open")))
extern int uni_host_path_open(const uni_u8 *, uni_u32, int);
__attribute__((import_module("env"), import_name("file_read")))
extern int uni_host_file_read(int, uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("file_write")))
extern int uni_host_file_write(int, const uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("file_close")))
extern int uni_host_file_close(int);
__attribute__((import_module("env"), import_name("file_sync")))
extern int uni_host_file_sync(int);
__attribute__((import_module("env"), import_name("file_modified_ns")))
extern int uni_host_file_modified_ns(int, uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("file_size")))
extern uni_i64 uni_host_file_size(int);
__attribute__((import_module("env"), import_name("file_kind")))
extern int uni_host_file_kind(int);
__attribute__((import_module("env"), import_name("file_truncate")))
extern int uni_host_file_truncate(int, uni_u64);
#ifdef UNI_FILE_AT
__attribute__((import_module("env"), import_name("file_read_at")))
extern int uni_host_file_read_at(int, uni_u8 *, uni_u32, uni_u64);
#endif
"""
C_ENV_DIRS = """__attribute__((import_module("env"), import_name("dir_open")))
extern int uni_host_dir_open(int, const uni_u8 *, uni_u32, int);
__attribute__((import_module("env"), import_name("dir_list")))
extern int uni_host_dir_list(int, uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("dir_create")))
extern int uni_host_dir_create(int, const uni_u8 *, uni_u32, int);
__attribute__((import_module("env"), import_name("dir_change")))
extern int uni_host_dir_change(int, const uni_u8 *, uni_u32, int);
__attribute__((import_module("env"), import_name("dir_rename")))
extern int uni_host_dir_rename(int, const uni_u8 *, uni_u32, const uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("dir_mode")))
extern int uni_host_dir_mode(int, const uni_u8 *, uni_u32);
"""

_C_REPLACEMENTS = (
    ('__attribute__((import_module("env"), import_name("write")))\nextern void uni_host_write(const char *, uni_u32);\n',
     C_WASI_WRITE),
    ('__attribute__((import_module("env"), import_name("integer")))\nextern void uni_host_integer(uni_i64, int);\n',
     C_WASI_INTEGER),
    ('__attribute__((import_module("env"), import_name("read")))\nextern int uni_host_read(uni_u8 *, uni_u32);\n'
     '__attribute__((import_module("env"), import_name("write_bytes")))\n'
     'extern int uni_host_write_bytes(const uni_u8 *, uni_u32);\n', C_WASI_IO),
)


def wasi_c_source(source, manifest):
    """Rewrite emitted C so its Wasm build is a WASI command module."""
    if "__run" not in manifest:
        raise ValueError("E216 --wasi requires a main function")
    replacements = _C_REPLACEMENTS
    # The runtime defines uni_error_output twice, for Wasm and for native builds; the rest are calls.
    if source.count("uni_error_output(") > 2: replacements += ((C_ENV_WRITE_ERROR, C_WASI_WRITE_ERROR),)
    if C_ENV_FILES in source:
        files = (Path(__file__).parents[3] / "runtime/c/c_wasi_files_runtime.h").read_text()
        replacements += ((C_ENV_FILES, files),)
        if C_ENV_DIRS in source: replacements += ((C_ENV_DIRS, ""),)
    # One definition per kind of host; the rest are calls.
    if source.count("uni_monotonic_ns(") > 3: replacements += ((C_ENV_CLOCK, C_WASI_CLOCK),)
    if source.count("uni_wall_ns(") > 2: replacements += ((C_ENV_WALL, C_WASI_WALL),)
    if source.count("uni_sleep_ns(") > 3: replacements += ((C_ENV_SLEEP, C_WASI_SLEEP),)
    if C_ENV_RANDOM in source: replacements += ((C_ENV_RANDOM, C_WASI_RANDOM),)
    for old, new in replacements:
        if source.count(old) != 1:
            raise AssertionError(f"WASI adapter anchor not found once: {old.splitlines()[0]}")
        source = source.replace(old, new)
    from crank_lang.backends.c.os_host import wasi_os_c_source
    return wasi_os_c_source(source) + C_WASI_START


# Direct Wasm: scratch layout inside one interned static block.
_IOV, _DONE, _DIGITS_END, _SCRATCH = 0, 8, 40, 48


def install_wasi_imports(backend):
    backend.wasi_imports = {name: backend.module.import_function(WASI_MODULE, name, *signature)
                            for name, signature in WASI_IMPORTS.items()}


def _op(code):
    return bytes([code])


I32_EQZ, I32_ADD, I32_SUB, I64_EQZ, I64_LT_S, I64_LE_S, I64_SUB = 0x45, 0x6a, 0x6b, 0x50, 0x53, 0x57, 0x7d
I32_NE, I32_OR = 0x47, 0x72
I64_DIV_U, I64_REM_U, I32_WRAP_I64 = 0x80, 0x82, 0xa7


def install_wasi_io(backend, needed, node):
    """Define the private host functions over WASI; returns {name: function index}."""
    # Float output never reaches here: direct_wasm_io compiles core/format_float in.
    assert "number" not in needed
    for name in sorted(needed - SERVED): raise unsupported_import("env", name)
    # WASI hosts reject an unaligned iovec or result pointer, and interned text has no alignment.
    base, _ = backend.intern_string("\0" * (_SCRATCH + 8) + "uni-wasi-scratch", node)
    base = (base + 7) & ~7
    imports = backend.wasi_imports
    if needed & {"monotonic_ns", "wall_ns"}:  # before the first declared function
        name, *signature = CLOCK_IMPORT
        if name not in imports:
            imports[name] = backend.module.import_function(WASI_MODULE, name, *signature)
    if "sleep_ns" in needed:
        name, *signature = POLL_IMPORT
        if name not in imports:
            imports[name] = backend.module.import_function(WASI_MODULE, name, *signature)
        sleep_base, _ = backend.intern_string("\0" * (48 + 32 + 8 + 8) + "uni-wasi-sleep", node)
        sleep_base = (sleep_base + 7) & ~7

    if "random_fill" in needed:
        name, *signature = RANDOM_IMPORT
        imports[name] = backend.module.import_function(WASI_MODULE, name, *signature)

    def define_write_all(descriptor):
        """write_all(data, count) -> 0 or -1: fd_write until every byte is accepted."""
        write_all = backend.module.declare_function(("i32", "i32"), "i32")
        code = (OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
                + local_get(1) + _op(I32_EQZ) + OP["br_if"] + b"\x01"
                + const(base + _IOV, "i32") + local_get(0) + memory_op("i32.store")
                + const(base + _IOV, "i32") + local_get(1) + memory_op("i32.store", offset=4)
                + const(descriptor, "i32") + const(base + _IOV, "i32") + const(1, "i32") + const(base + _DONE, "i32")
                + call(imports["fd_write"])
                + OP["if"] + BLOCK_VOID + const(-1, "i32") + OP["return"] + OP["end"]
                + const(base + _DONE, "i32") + memory_op("i32.load") + local_set(2)
                + local_get(2) + _op(I32_EQZ)
                + OP["if"] + BLOCK_VOID + const(-1, "i32") + OP["return"] + OP["end"]
                + local_get(0) + local_get(2) + _op(I32_ADD) + local_set(0)
                + local_get(1) + local_get(2) + _op(I32_SUB) + local_set(1)
                + OP["br"] + b"\x00" + OP["end"] + OP["end"] + const(0, "i32"))
        backend.module.define_function(write_all, ("i32",), code)
        return write_all

    write_all = define_write_all(1)
    from crank_lang.backends.direct_wasm.wasi_files import install_wasi_files
    functions = install_wasi_files(backend, needed)
    if "random_fill" in needed:
        random_fill = backend.module.declare_function(("i32", "i32"), "i32")
        code = (local_get(1) + const(65536, "i32") + OP["i32.gt_u"]
                + OP["if"] + BLOCK_VOID + OP["unreachable"] + OP["end"]
                + local_get(1) + OP["i32.eqz"] + OP["if"] + BLOCK_VOID
                + const(0, "i32") + OP["return"] + OP["end"]
                + local_get(0) + local_get(1) + call(imports["random_get"]) + local_set(2))
        for statuses, result in (((0,), 0), (_RANDOM_DENIED, -5), (_RANDOM_UNAVAILABLE, -2)):
            for status in statuses:
                code += (local_get(2) + const(status, "i32") + OP["i32.eq"]
                         + OP["if"] + BLOCK_VOID + const(result, "i32") + OP["return"] + OP["end"])
        backend.module.define_function(random_fill, ("i32",), code + const(-1, "i32"))
        functions["random_fill"] = random_fill
    if "write_error" in needed:
        functions["write_error"] = define_write_all(2)
    if "write" in needed or "integer" in needed:
        write = backend.module.declare_function(("i32", "i32"), None)
        backend.module.define_function(write, (), local_get(0) + local_get(1) + call(write_all) + OP["drop"])
        functions["write"] = write
    if "write_bytes" in needed:
        functions["write_bytes"] = write_all
    if "read" in needed:
        read = backend.module.declare_function(("i32", "i32"), "i32")
        code = (const(base + _IOV, "i32") + local_get(0) + memory_op("i32.store")
                + const(base + _IOV, "i32") + local_get(1) + memory_op("i32.store", offset=4)
                + const(0, "i32") + const(base + _IOV, "i32") + const(1, "i32") + const(base + _DONE, "i32")
                + call(imports["fd_read"])
                + OP["if"] + BLOCK_VOID + const(-1, "i32") + OP["return"] + OP["end"]
                + const(base + _DONE, "i32") + memory_op("i32.load"))
        backend.module.define_function(read, (), code)
        functions["read"] = read
    if "monotonic_ns" in needed:
        clock = backend.module.declare_function((), "i64")
        code = (const(MONOTONIC_CLOCK, "i32") + const(1, "i64") + const(base + _DONE, "i32") + call(imports["clock_time_get"])
                + OP["if"] + BLOCK_VOID + OP["unreachable"] + OP["end"]
                + const(base + _DONE, "i32") + memory_op("i64.load"))
        backend.module.define_function(clock, (), code)
        functions["monotonic_ns"] = clock
    if "wall_ns" in needed:
        wall = backend.module.declare_function((), "i64")
        code = (const(WALL_CLOCK, "i32") + const(1, "i64") + const(base + _DONE, "i32") + call(imports["clock_time_get"])
                + OP["if"] + BLOCK_VOID + OP["unreachable"] + OP["end"]
                + const(base + _DONE, "i32") + memory_op("i64.load"))
        backend.module.define_function(wall, (), code)
        functions["wall_ns"] = wall
    if "sleep_ns" in needed:
        # One relative subscription to the monotonic clock (C_WASI_SLEEP); the rest of it stays zero.
        sleep = backend.module.declare_function(("i64",), None)
        code = (local_get(0) + const(0, "i64") + _op(I64_LE_S) + OP["if"] + BLOCK_VOID + OP["return"] + OP["end"]
                + const(sleep_base + 16, "i32") + const(MONOTONIC_CLOCK, "i32") + memory_op("i32.store")
                + const(sleep_base + 24, "i32") + local_get(0) + memory_op("i64.store")
                # Poison the event errno and reset the count before every poll, including retries.
                + const(sleep_base + 56, "i32") + const(65535, "i32") + memory_op("i32.store")
                + const(sleep_base + 80, "i32") + const(0, "i32") + memory_op("i32.store")
                + const(sleep_base, "i32") + const(sleep_base + 48, "i32") + const(1, "i32") + const(sleep_base + 80, "i32")
                + call(imports["poll_oneoff"])
                + const(sleep_base + 80, "i32") + memory_op("i32.load") + const(1, "i32") + _op(I32_NE) + _op(I32_OR)
                + const(sleep_base + 56, "i32") + memory_op("i32.load16_u") + _op(I32_OR)
                + const(sleep_base + 58, "i32") + memory_op("i32.load8_u") + _op(I32_OR)
                + OP["if"] + BLOCK_VOID + OP["unreachable"] + OP["end"])
        backend.module.define_function(sleep, (), code)
        functions["sleep_ns"] = sleep
    if "integer" in needed:
        integer = backend.module.declare_function(("i64", "i32"), None)
        # params: value(0) is_unsigned(1); locals: at(2) magnitude(3) negative(4)
        code = (local_get(0) + local_set(3)
                + local_get(1) + _op(I32_EQZ) + local_get(0) + const(0, "i64") + _op(I64_LT_S)
                + bytes([0x71]) + local_set(4)  # i32.and
                + local_get(4) + OP["if"] + BLOCK_VOID
                + const(0, "i64") + local_get(0) + _op(I64_SUB) + local_set(3) + OP["end"]
                + const(base + _DIGITS_END, "i32") + local_set(2)
                + OP["loop"] + BLOCK_VOID
                + local_get(2) + const(1, "i32") + _op(I32_SUB) + local_set(2)
                + local_get(2) + local_get(3) + const(10, "i64") + _op(I64_REM_U) + _op(I32_WRAP_I64)
                + const(48, "i32") + _op(I32_ADD) + memory_op("i32.store8")
                + local_get(3) + const(10, "i64") + _op(I64_DIV_U) + local_set(3)
                + local_get(3) + _op(I64_EQZ) + _op(I32_EQZ) + OP["br_if"] + b"\x00" + OP["end"]
                + local_get(4) + OP["if"] + BLOCK_VOID
                + local_get(2) + const(1, "i32") + _op(I32_SUB) + local_set(2)
                + local_get(2) + const(45, "i32") + memory_op("i32.store8") + OP["end"]
                + local_get(2) + const(base + _DIGITS_END, "i32") + local_get(2) + _op(I32_SUB)
                + call(functions["write"]))
        backend.module.define_function(integer, ("i32", "i64", "i32"), code)
        functions["integer"] = integer
    return functions


def define_wasi_start(backend, run_index):
    start = backend.module.declare_function((), None, export="_start")
    backend.module.define_function(start, (), call(run_index) + call(backend.wasi_imports["proc_exit"]))
