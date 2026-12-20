"""WASI preview 1 program arguments and environment for the direct Wasm backend.

collect(out, name, count, token) fills the os.args / os.env result at out with
no scratch heap: args_sizes_get / environ_sizes_get write their two counts into
the zeroed result itself, one block of exactly count pointers plus the string
bytes comes from the caller's allocator (token 0 is the system allocator), the
vector call fills it with the strings first and the pointers after them, and the
payload is compacted to the block start. os.args is the arguments after argv[0],
each followed by one NUL byte; os.env is the value of the first "KEY=VALUE"
entry whose key equals the name bytes. A hosted arena block is trimmed to the
payload, which is the newest block of that arena.

Module refuses function imports after the first declare_function(), so the
WASI imports come from import_wasi_os(), which must run where install_wasi_imports
runs.
"""
from crank_lang.backends.direct_wasm.wasm_binary import BLOCK_VOID, OP, call, const, local_get, local_set, local_tee, memory_copy, memory_op

WASI_MODULE = "wasi_snapshot_preview1"
WASI_OS_IMPORTS = {
    "args": {"args_sizes_get": (("i32", "i32"), "i32"), "args_get": (("i32", "i32"), "i32")},
    "env": {"environ_sizes_get": (("i32", "i32"), "i32"), "environ_get": (("i32", "i32"), "i32")},
}
EQUALS = 0x3D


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


def install_wasi_collect(backend, kind, fail, payload, layout, messages, cap):
    """Define collect(out, name, count, token) for kind; returns its function index.

    fail(message) sets the error at out and returns; messages are (not set,
    host query failed, allocation failed)."""
    imports = getattr(backend, "wasi_imports", None) or {}
    missing = [name for name in WASI_OS_IMPORTS[kind] if name not in imports]
    if missing:
        raise AssertionError(f"import_wasi_os() must run before declare_function(); missing {missing}")
    alloc = backend.allocator
    if alloc is None or getattr(alloc, "allocate_from", None) is None:
        raise AssertionError("WASI args/env need an allocator with allocate_from")
    sizes_get, vector_get = (imports[name] for name in WASI_OS_IMPORTS[kind])
    not_set, host_failed, no_memory = messages
    out, name, name_len, token = range(4)
    entries, size, block, i, start, j, length, used, old, slot, vector = range(4, 15)
    data_at, len_at, cap_at = (payload + layout.offset(field) for field in ("data", "len", "capacity"))
    # The two i32 counts land in the zeroed len field of the result, then it is zeroed again.
    code = local_get(out) + const(len_at, "i32") + OP["i32.add"]
    code += local_get(out) + const(len_at + 4, "i32") + OP["i32.add"] + call(sizes_get)
    code += OP["if"] + BLOCK_VOID + fail(host_failed) + OP["end"]
    code += local_get(out) + memory_op("i32.load", 0, len_at) + local_set(entries)
    code += local_get(out) + memory_op("i32.load", 0, len_at + 4) + local_set(size)
    code += local_get(out) + const(0, "i64") + memory_op("i64.store", 0, len_at)
    if kind == "args":
        code += local_get(entries) + const(1, "i32") + OP["i32.le_u"] + OP["if"] + BLOCK_VOID + OP["return"] + OP["end"]
    else:
        code += local_get(entries) + OP["i32.eqz"] + OP["if"] + BLOCK_VOID + fail(not_set) + OP["end"]
    # The pointer vector starts at the string bytes rounded up to 4: WASI hosts
    # require aligned u32 pointers (wasmtime traps on an unaligned vector).
    code += local_get(size) + const(3, "i32") + OP["i32.add"] + const(-4, "i32") + OP["i32.and"] + local_set(vector)
    # Size first: exactly the pointers, the strings and that padding, nothing hidden.
    code += local_get(entries) + OP["i64.extend_i32_u"] + const(4, "i64") + OP["i64.mul"]
    code += local_get(size) + OP["i64.extend_i32_u"] + OP["i64.add"] + const(3, "i64") + OP["i64.add"]
    code += const(cap, "i64") + OP["i64.gt_u"] + OP["if"] + BLOCK_VOID + fail(no_memory) + OP["end"]
    code += local_get(token) + local_get(entries) + const(4, "i32") + OP["i32.mul"] + local_get(vector) + OP["i32.add"]
    code += OP["i64.extend_i32_u"] + call(alloc.allocate_from) + local_tee(block)
    code += OP["i32.eqz"] + OP["if"] + BLOCK_VOID + fail(no_memory) + OP["end"]
    # Strings at the block start, pointers after them: compaction never overwrites a pointer.
    code += local_get(block) + local_get(vector) + OP["i32.add"] + local_get(block) + call(vector_get)
    code += OP["if"] + BLOCK_VOID + local_get(block) + call(alloc.release) + fail(host_failed) + OP["end"]

    def entry(index):
        return (local_get(block) + local_get(vector) + OP["i32.add"] + local_get(index) + const(4, "i32")
                + OP["i32.mul"] + OP["i32.add"] + memory_op("i32.load", 0) + local_set(start))

    if kind == "args":
        code += const(1, "i32") + local_set(i) + const(0, "i32") + local_set(used)
        code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
        code += local_get(i) + local_get(entries) + OP["i32.ge_u"] + OP["br_if"] + b"\x01"
        code += entry(i) + _strlen(start, length)
        code += local_get(length) + const(1, "i32") + OP["i32.add"] + local_set(length)
        code += local_get(block) + local_get(used) + OP["i32.add"] + local_get(start) + local_get(length) + memory_copy()
        code += local_get(used) + local_get(length) + OP["i32.add"] + local_set(used)
        code += local_get(i) + const(1, "i32") + OP["i32.add"] + local_set(i)
        code += OP["br"] + b"\x00" + OP["end"] + OP["end"]
    else:
        code += OP["block"] + BLOCK_VOID
        code += const(0, "i32") + local_set(i)
        code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
        code += local_get(i) + local_get(entries) + OP["i32.ge_u"] + OP["br_if"] + b"\x01"
        code += entry(i) + local_get(i) + const(1, "i32") + OP["i32.add"] + local_set(i)
        # The first '=' ends the key, even when the value contains another '='.
        code += const(0, "i32") + local_set(j)
        code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
        code += local_get(j) + local_get(name_len) + OP["i32.ge_u"] + OP["br_if"] + b"\x01"
        code += local_get(start) + local_get(j) + OP["i32.add"] + memory_op("i32.load8_u") + local_tee(length)
        code += OP["i32.eqz"] + OP["br_if"] + b"\x02"
        code += local_get(length) + const(EQUALS, "i32") + OP["i32.eq"] + OP["br_if"] + b"\x02"
        code += local_get(length) + local_get(name) + local_get(j) + OP["i32.add"] + memory_op("i32.load8_u")
        code += OP["i32.ne"] + OP["br_if"] + b"\x02"
        code += local_get(j) + const(1, "i32") + OP["i32.add"] + local_set(j)
        code += OP["br"] + b"\x00" + OP["end"] + OP["end"]
        code += local_get(start) + local_get(name_len) + OP["i32.add"] + memory_op("i32.load8_u")
        code += const(EQUALS, "i32") + OP["i32.ne"] + OP["br_if"] + b"\x00"
        code += local_get(start) + local_get(name_len) + OP["i32.add"] + const(1, "i32") + OP["i32.add"] + local_set(start)
        code += _strlen(start, used)
        code += local_get(block) + local_get(start) + local_get(used) + memory_copy()
        code += OP["br"] + b"\x02" + OP["end"] + OP["end"]
        code += local_get(block) + call(alloc.release) + fail(not_set)
        code += OP["end"]
    # An empty payload owns no block, as on the other backends.
    code += local_get(used) + OP["i32.eqz"] + OP["if"] + BLOCK_VOID + local_get(block) + call(alloc.release) + OP["return"] + OP["end"]
    arena_lookup = getattr(alloc, "arena_lookup", None)
    if arena_lookup is not None:
        # Give the arena back what the payload does not use: header word 1 holds the
        # rounded payload size and slot word 16 the bytes carved so far.
        code += local_get(token) + OP["i64.eqz"] + OP["i32.eqz"] + OP["if"] + BLOCK_VOID
        code += local_get(token) + call(arena_lookup) + local_set(slot)
        code += local_get(block) + const(12, "i32") + OP["i32.sub"] + memory_op("i32.load", 2) + local_set(old)
        code += local_get(used) + const(15, "i32") + OP["i32.add"] + const(-16, "i32") + OP["i32.and"] + local_set(length)
        code += local_get(slot) + local_get(slot) + memory_op("i64.load", 3, 16)
        code += local_get(old) + local_get(length) + OP["i32.sub"] + OP["i64.extend_i32_u"] + OP["i64.sub"]
        code += memory_op("i64.store", 3, 16)
        code += local_get(block) + const(12, "i32") + OP["i32.sub"] + local_get(length) + memory_op("i32.store", 2)
        code += OP["end"]
    code += local_get(out) + local_get(block) + memory_op("i32.store", 0, data_at)
    code += local_get(out) + local_get(used) + OP["i64.extend_i32_u"] + memory_op("i64.store", 0, len_at)
    code += local_get(out) + local_get(used) + OP["i64.extend_i32_u"] + memory_op("i64.store", 0, cap_at)
    index = backend.module.declare_function(("i32", "i32", "i32", "i64"), None)
    backend.module.define_function(index, ("i32",) * 11, code)
    return index
