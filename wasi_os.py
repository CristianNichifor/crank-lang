"""WASI preview 1 program arguments and environment for the direct Wasm backend.

args(ptr, cap) -> i32: arguments after argv[0], each followed by one NUL byte,
concatenated; returns the total payload length and writes min(total, cap) bytes.
env(name_ptr, name_len, ptr, cap) -> i32: the value of the first "KEY=VALUE"
entry whose key equals the name bytes; returns its length (no NUL) and writes
min(length, cap) bytes, or -1 when absent. Both return -2 on host failure.

Module refuses function imports after the first declare_function(), so the
WASI imports come from import_wasi_os(), which must run where install_wasi_imports
runs. install_wasi_os() runs after the shared allocator is installed and takes
its scratch from it, releasing it before returning.
"""
from wasm_binary import BLOCK_VOID, OP, call, const, local_get, local_set, local_tee, memory_copy, memory_op

WASI_MODULE = "wasi_snapshot_preview1"
WASI_OS_IMPORTS = {
    "args": {"args_sizes_get": (("i32", "i32"), "i32"), "args_get": (("i32", "i32"), "i32")},
    "env": {"environ_sizes_get": (("i32", "i32"), "i32"), "environ_get": (("i32", "i32"), "i32")},
}
HOST_FAILURE, NOT_FOUND, EQUALS = -2, -1, 0x3D


def import_wasi_os(backend, needed):
    """Import the WASI calls behind needed into backend.wasi_imports; call before any declare_function."""
    imports = getattr(backend, "wasi_imports", None)
    if imports is None:
        imports = backend.wasi_imports = {}
    for kind in sorted(needed):
        for name, signature in WASI_OS_IMPORTS[kind].items():
            if name not in imports:
                imports[name] = backend.module.import_function(WASI_MODULE, name, *signature)


def _strlen(start, length):
    """length = bytes before the NUL at start."""
    return (const(0, "i32") + local_set(length)
            + OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
            + local_get(start) + local_get(length) + OP["i32.add"] + memory_op("i32.load8_u")
            + OP["i32.eqz"] + OP["br_if"] + b"\x01"
            + local_get(length) + const(1, "i32") + OP["i32.add"] + local_set(length)
            + OP["br"] + b"\x00" + OP["end"] + OP["end"])


def _fail(release, block=None):
    code = b"" if block is None else local_get(block) + call(release)
    return OP["if"] + BLOCK_VOID + code + const(HOST_FAILURE, "i32") + OP["return"] + OP["end"]


def _load_vector(allocate, release, sizes_get, vector_get, sizes, block, count, size_tmp, empty):
    """Fetch the WASI string vector: block holds count pointers then the strings."""
    return (const(8, "i64") + call(allocate) + local_tee(sizes) + OP["i32.eqz"] + _fail(release)
            + local_get(sizes) + local_get(sizes) + const(4, "i32") + OP["i32.add"]
            + call(sizes_get) + _fail(release, sizes)
            + local_get(sizes) + memory_op("i32.load", 2) + local_set(count)
            + local_get(sizes) + memory_op("i32.load", 2, 4) + local_set(size_tmp)
            + local_get(sizes) + call(release)
            + local_get(count) + OP["i32.eqz"]
            + OP["if"] + BLOCK_VOID + const(empty, "i32") + OP["return"] + OP["end"]
            + local_get(count) + OP["i64.extend_i32_u"] + const(4, "i64") + OP["i64.mul"]
            + local_get(size_tmp) + OP["i64.extend_i32_u"] + OP["i64.add"]
            + call(allocate) + local_tee(block) + OP["i32.eqz"] + _fail(release)
            + local_get(block) + local_get(block) + local_get(count) + const(4, "i32") + OP["i32.mul"]
            + OP["i32.add"] + call(vector_get) + _fail(release, block))


def _install_args(backend, allocate, release, imports):
    index = backend.module.declare_function(("i32", "i32"), "i32")
    ptr, cap = 0, 1
    sizes, block, argc, i, start, length, out, n = range(2, 10)
    code = (_load_vector(allocate, release, imports["args_sizes_get"], imports["args_get"],
                         sizes, block, argc, length, 0)
            + const(1, "i32") + local_set(i) + const(0, "i32") + local_set(out)
            + OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
            + local_get(i) + local_get(argc) + OP["i32.ge_u"] + OP["br_if"] + b"\x01"
            + local_get(block) + local_get(i) + const(4, "i32") + OP["i32.mul"] + OP["i32.add"]
            + memory_op("i32.load", 2) + local_set(start)
            + _strlen(start, length)
            + local_get(length) + const(1, "i32") + OP["i32.add"] + local_set(length)
            # Copy what still fits: n = min(length, cap - out).
            + local_get(out) + local_get(cap) + OP["i32.lt_u"] + OP["if"] + BLOCK_VOID
            + local_get(length) + local_get(cap) + local_get(out) + OP["i32.sub"] + local_tee(n)
            + local_get(length) + local_get(n) + OP["i32.lt_u"] + OP["select"] + local_set(n)
            + local_get(ptr) + local_get(out) + OP["i32.add"] + local_get(start) + local_get(n) + memory_copy()
            + OP["end"]
            + local_get(out) + local_get(length) + OP["i32.add"] + local_set(out)
            + local_get(i) + const(1, "i32") + OP["i32.add"] + local_set(i)
            + OP["br"] + b"\x00" + OP["end"] + OP["end"]
            + local_get(block) + call(release) + local_get(out))
    backend.module.define_function(index, ("i32",) * 8, code)
    return index


def _install_env(backend, allocate, release, imports):
    index = backend.module.declare_function(("i32", "i32", "i32", "i32"), "i32")
    name, name_len, ptr, cap = 0, 1, 2, 3
    sizes, block, count, i, start, j, length, n = range(4, 12)
    code = (_load_vector(allocate, release, imports["environ_sizes_get"], imports["environ_get"],
                         sizes, block, count, length, NOT_FOUND)
            + const(0, "i32") + local_set(i)
            + OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
            + local_get(i) + local_get(count) + OP["i32.ge_u"] + OP["br_if"] + b"\x01"
            + local_get(block) + local_get(i) + const(4, "i32") + OP["i32.mul"] + OP["i32.add"]
            + memory_op("i32.load", 2) + local_set(start)
            + local_get(i) + const(1, "i32") + OP["i32.add"] + local_set(i)
            # Key bytes must match; an entry's NUL ends it, so it never matches a name byte.
            + const(0, "i32") + local_set(j)
            + OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
            + local_get(j) + local_get(name_len) + OP["i32.ge_u"] + OP["br_if"] + b"\x01"
            + local_get(start) + local_get(j) + OP["i32.add"] + memory_op("i32.load8_u") + local_tee(length)
            + OP["i32.eqz"] + OP["br_if"] + b"\x02"
            + local_get(length) + local_get(name) + local_get(j) + OP["i32.add"] + memory_op("i32.load8_u")
            + OP["i32.ne"] + OP["br_if"] + b"\x02"
            + local_get(j) + const(1, "i32") + OP["i32.add"] + local_set(j)
            + OP["br"] + b"\x00" + OP["end"] + OP["end"]
            + local_get(start) + local_get(name_len) + OP["i32.add"] + memory_op("i32.load8_u")
            + const(EQUALS, "i32") + OP["i32.ne"] + OP["br_if"] + b"\x00"
            + local_get(start) + local_get(name_len) + OP["i32.add"] + const(1, "i32") + OP["i32.add"]
            + local_set(start)
            + _strlen(start, length)
            + local_get(length) + local_get(cap) + local_get(length) + local_get(cap) + OP["i32.lt_u"]
            + OP["select"] + local_set(n)
            + local_get(ptr) + local_get(start) + local_get(n) + memory_copy()
            + local_get(block) + call(release) + local_get(length) + OP["return"]
            + OP["end"] + OP["end"]
            + local_get(block) + call(release) + const(NOT_FOUND, "i32"))
    backend.module.define_function(index, ("i32",) * 8, code)
    return index


def install_wasi_os(backend, needed):
    """Define the WASI args/env host functions in needed; returns {name: function index}."""
    unknown = set(needed) - set(WASI_OS_IMPORTS)
    if unknown:
        raise ValueError(f"unknown WASI OS functions: {sorted(unknown)}")
    imports = getattr(backend, "wasi_imports", None) or {}
    missing = [name for kind in needed for name in WASI_OS_IMPORTS[kind] if name not in imports]
    if missing:
        raise AssertionError(f"import_wasi_os() must run before declare_function(); missing {missing}")
    allocator = backend.allocator
    if allocator is None or allocator.allocate is None:
        raise AssertionError("WASI args/env need the general allocator")
    functions = {}
    if "args" in needed:
        functions["args"] = _install_args(backend, allocator.allocate, allocator.release, imports)
    if "env" in needed:
        functions["env"] = _install_env(backend, allocator.allocate, allocator.release, imports)
    return functions
