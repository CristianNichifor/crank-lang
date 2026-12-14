"""core.fs and core.dir over WASI preview 1 for the direct Wasm backend.

The same code as runtime/c/c_wasi_files_runtime.h, statuses included: every path
is opened one name at a time, beneath the directory before it, and no link is
followed, so neither ".." nor a link can leave the directory it starts from. Only a program that reaches a file call gets any of it.
"""
from crank_lang.backends.direct_wasm.wasm_binary import (BLOCK_VOID, OP, VALTYPE, call, const, global_get, global_set,
                                                         local_get, local_set, local_tee, memory_op)

WASI_MODULE = "wasi_snapshot_preview1"
_OPENS = {
    "path_open": (("i32", "i32", "i32", "i32", "i32", "i64", "i64", "i32", "i32"), "i32"),
    "path_filestat_get": (("i32", "i32", "i32", "i32", "i32"), "i32"),
    "fd_filestat_get": (("i32", "i32"), "i32"),
    "fd_prestat_get": (("i32", "i32"), "i32"),
    "fd_prestat_dir_name": (("i32", "i32", "i32"), "i32"),
    "fd_close": (("i32",), "i32"),
}
# The WASI calls behind each env import; fd_read and fd_write are always imported. A
# directory opens files only for reading, so it never truncates one.
WASI_FILE_IMPORTS = {"file_open": {**_OPENS, "fd_filestat_set_size": (("i32", "i64"), "i32")}, "dir_open": _OPENS, "file_close": {"fd_close": _OPENS["fd_close"]},
                     "dir_list": {"fd_readdir": (("i32", "i32", "i32", "i64", "i32"), "i32")}}

FAILED, UNAVAILABLE, LINK, NOT_FOUND, DENIED, EXISTS, IS_DIRECTORY, NOT_DIRECTORY, NOT_REGULAR, INVALID_PATH = range(-1, -11, -1)
# WASI errno to open status (HOST-ABI.md); any other is FAILED.
CAUSES = {44: NOT_FOUND, 2: DENIED, 63: DENIED, 69: DENIED, 76: DENIED, 20: EXISTS, 31: IS_DIRECTORY,
          54: NOT_DIRECTORY, 60: NOT_REGULAR, 25: INVALID_PATH, 37: INVALID_PATH, 32: LINK}
# Each handle asks for the rights it uses. A directory gets the right to create below it only
# on the way to a file that is written, never as a DirCap.
READ_RIGHTS = 1 << 1 | 1 << 21  # fd_read, fd_filestat_get
WRITE_RIGHTS = 1 << 6 | 1 << 21 | 1 << 22  # fd_write, fd_filestat_get, fd_filestat_set_size
CREATE_RIGHT = 1 << 10  # path_create_file
SEEK_RIGHT = 1 << 2  # node:wasi wants it of the directory a file is opened for writing in
TRIES = 16  # how often to start again when another program changes the tree in between
EXIST, NOENT = 20, 44
DIRECTORY_RIGHTS = 1 << 13 | 1 << 14 | 1 << 18 | 1 << 21  # path_open, fd_readdir, path_filestat_get, fd_filestat_get
# What the last name of a path opens as; the last three are the modes of file_open.
DIRECTORY, REGULAR, READ, WRITE, NEW = range(5)
_LISTING = 4096  # bytes of the first fd_readdir
_GROWTH = 16
# Scratch offsets: an opened descriptor, the filestats of a name and of what it opened as,
# a prestat, one name byte, an iovec and its count.
_FD, _NAMED, _OPENED, _GIVEN, _NAME, _IOV, _DONE, _SCRATCH = 0, 8, 72, 136, 144, 152, 160, 168


def import_wasi_files(backend, needed):
    """Import the WASI calls behind needed; call before any declare_function."""
    for name in sorted(needed & WASI_FILE_IMPORTS.keys()):
        for call_name, signature in WASI_FILE_IMPORTS[name].items():
            if call_name not in backend.wasi_imports:
                backend.wasi_imports[call_name] = backend.module.import_function(WASI_MODULE, call_name, *signature)


def i32(value):
    return const(value, "i32")


def equal(index, value):
    return local_get(index) + i32(value) + OP["i32.eq"]


def when(condition, body):
    return condition + OP["if"] + BLOCK_VOID + body + OP["end"]


def either(condition, yes, no, result="i32"):
    return condition + OP["if"] + VALTYPE[result] + yes + OP["else"] + no + OP["end"]


def answer(status):
    return i32(status) + OP["return"]


def install_wasi_files(backend, needed):
    """Define the file host functions in needed over WASI; returns {name: function index}."""
    if not any(name.startswith(("file_", "dir_")) for name in needed):
        return {}
    base = backend.pool_end = (backend.pool_end + 7) & ~7
    backend.pool_end += _SCRATCH
    imports, functions = backend.wasi_imports, {}

    def define(params, locals_, code):
        index = backend.module.declare_function(("i32",) * params, "i32")
        backend.module.define_function(index, ("i32",) * locals_, code)
        return index

    if needed & {"file_open", "dir_open"}:
        open_name = _define_open_name(imports, base, define)
        open_path = _define_open_path(imports, open_name, define)
        root = _define_root(imports, base, define)
    if "file_open" in needed:
        path, length, mode, start = range(4)
        functions["file_open"] = define(3, 1, (
            call(root) + local_set(start)
            + when(local_get(start) + i32(0) + OP["i32.lt_s"], answer(UNAVAILABLE))
            + local_get(start) + local_get(path) + local_get(length) + local_get(mode) + i32(READ) + OP["i32.add"] + call(open_path)))
    if "dir_open" in needed:
        handle, path, length, directory, start = range(5)
        # A fresh handle for the root, so that closing it leaves the embedder's open.
        functions["dir_open"] = define(4, 1, (
            when(local_get(handle) + i32(0) + OP["i32.ge_s"],
                 local_get(handle) + local_get(path) + local_get(length)
                 + i32(DIRECTORY) + i32(REGULAR) + local_get(directory) + OP["select"] + call(open_path) + OP["return"])
            + when(local_get(length), answer(INVALID_PATH))
            + when(call(root) + local_tee(start) + i32(0) + OP["i32.lt_s"], answer(UNAVAILABLE))
            + i32(base + _NAME) + i32(46) + memory_op("i32.store8")
            + local_get(start) + i32(base + _NAME) + i32(1) + i32(DIRECTORY) + i32(DIRECTORY) + call(open_name)))
    if "file_read" in needed:
        file, data, capacity = range(3)
        functions["file_read"] = define(3, 0, (
            i32(base + _IOV) + local_get(data) + memory_op("i32.store")
            + i32(base + _IOV) + local_get(capacity) + memory_op("i32.store", offset=4)
            + when(local_get(file) + i32(base + _IOV) + i32(1) + i32(base + _DONE) + call(imports["fd_read"]), answer(-1))
            + i32(base + _DONE) + memory_op("i32.load")))
    if "file_write" in needed:
        file, data, count, done = range(4)
        functions["file_write"] = define(3, 1, (
            OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
            + local_get(count) + OP["i32.eqz"] + OP["br_if"] + b"\x01"
            + i32(base + _IOV) + local_get(data) + memory_op("i32.store")
            + i32(base + _IOV) + local_get(count) + memory_op("i32.store", offset=4)
            + when(local_get(file) + i32(base + _IOV) + i32(1) + i32(base + _DONE) + call(imports["fd_write"]), answer(-1))
            + when(i32(base + _DONE) + memory_op("i32.load") + local_tee(done) + OP["i32.eqz"], answer(-1))
            + local_get(data) + local_get(done) + OP["i32.add"] + local_set(data)
            + local_get(count) + local_get(done) + OP["i32.sub"] + local_set(count)
            + OP["br"] + b"\x00" + OP["end"] + OP["end"] + i32(0)))
    if "dir_list" in needed:
        functions["dir_list"] = backend.module.declare_function(("i32",) * 3, "i32")  # define_dir_list, after the allocator
        backend.dir_list_scratch = base, backend.pool_end
        backend.pool_end += _LISTING
    if "file_close" in needed:
        functions["file_close"] = imports["fd_close"]
    return functions


def _define_open_name(imports, base, define):
    """open_name(dir, name, count, kind, last): one name beneath dir, as a directory on the way
    to last, or at the end as last itself. The look before names the cause, and keeps Wasmtime
    from waiting for the writer of a FIFO. The name can change after it, and node:wasi follows
    a link even without symlink_follow. So only excl, which follows none, makes a file, what
    opened must also be what the name itself is, and only then is a file truncated."""
    # refusal(kind, type): why a name of this type cannot open as kind, or 0.
    directory = equal(0, DIRECTORY)
    refusal = define(2, 0, (
        when(local_get(1) + i32(0) + OP["i32.lt_s"], answer(0))
        + when(equal(0, NEW), answer(EXISTS))
        + when(equal(1, 7), answer(LINK))
        + when(directory, i32(0) + i32(NOT_DIRECTORY) + equal(1, 3) + OP["select"] + OP["return"])
        + when(equal(1, 3), answer(IS_DIRECTORY))
        + i32(NOT_REGULAR) + i32(0) + equal(0, REGULAR) + local_get(1) + i32(4) + OP["i32.ne"] + OP["i32.and"] + OP["select"]))
    dir_, name, count, kind, last, cause, type_, status, tries = range(9)
    file = cause  # the descriptor, once the open worked
    directory = equal(kind, DIRECTORY)
    writes = local_get(last) + i32(WRITE) + OP["i32.ge_s"]
    # The type of the name itself, links not followed, or -1.
    look = either(local_get(dir_) + i32(0) + local_get(name) + local_get(count) + i32(base + _NAMED)
                  + call(imports["path_filestat_get"]), i32(-1), i32(base + _NAMED) + memory_op("i32.load8_u", offset=16))

    def rights(below, file):
        """Those of a directory or a file, each given as (reading, writing)."""
        reading, writing = (const(below[i], "i64") + const(file[i], "i64") + directory + OP["select"] for i in (0, 1))
        return writing + reading + writes + OP["select"]

    def differs(offset):
        return (i32(base + _NAMED) + memory_op("i64.load", offset=offset)
                + i32(base + _OPENED) + memory_op("i64.load", offset=offset) + OP["i64.ne"])

    make = equal(kind, NEW) + equal(kind, WRITE) + local_get(type_) + i32(0) + OP["i32.lt_s"] + OP["i32.and"] + OP["i32.or"]
    code = OP["loop"] + BLOCK_VOID
    code += when(local_get(kind) + look + local_tee(type_) + call(refusal) + local_tee(status), local_get(status) + OP["return"])
    code += local_get(dir_) + i32(0) + local_get(name) + local_get(count)
    code += either(directory, i32(2), either(make, i32(1 | 4), i32(0)))  # directory; creat and excl
    below = DIRECTORY_RIGHTS, DIRECTORY_RIGHTS | CREATE_RIGHT
    code += rights(below, (READ_RIGHTS, WRITE_RIGHTS))
    code += rights((below[0] | READ_RIGHTS, below[1] | WRITE_RIGHTS | SEEK_RIGHT), (0, 0))
    code += i32(4) + i32(0) + equal(kind, REGULAR) + OP["select"]
    code += i32(base + _FD) + call(imports["path_open"]) + local_set(cause)
    # Directly in a when of the loop.
    look_again = (when(local_get(tries) + i32(1) + OP["i32.add"] + local_tee(tries) + i32(TRIES) + OP["i32.lt_u"], OP["br"] + b"\x02")
                  + answer(FAILED))
    # The name was made or removed since the look.
    moved = local_get(cause) + i32(EXIST) + i32(NOENT) + make + OP["select"] + OP["i32.eq"]
    code += when(equal(kind, WRITE) + moved + OP["i32.and"], look_again)
    code += when(local_get(cause), b"".join(when(equal(cause, errno), answer(status)) for errno, status in CAUSES.items())
                 + answer(FAILED))
    code += i32(base + _FD) + memory_op("i32.load") + local_set(file)
    code += when(make, local_get(file) + OP["return"])
    failed = i32(FAILED) + local_set(status)
    close = local_get(file) + call(imports["fd_close"]) + OP["drop"]
    code += local_get(kind) + look + local_tee(type_) + call(refusal) + local_set(status)
    code += when(local_get(status) + OP["i32.eqz"],
                 when(local_get(file) + i32(base + _OPENED) + call(imports["fd_filestat_get"]), failed))
    replaced = local_get(type_) + i32(0) + OP["i32.lt_s"] + differs(0) + OP["i32.or"] + differs(8) + OP["i32.or"]
    code += when(local_get(status) + OP["i32.eqz"] + replaced + OP["i32.and"], close + look_again)
    if "fd_filestat_set_size" in imports:
        code += when(local_get(status) + OP["i32.eqz"] + equal(kind, WRITE) + OP["i32.and"] + equal(type_, 4) + OP["i32.and"],
                     when(i32(base + _OPENED) + memory_op("i64.load", offset=32) + OP["i64.eqz"] + OP["i32.eqz"],
                          when(local_get(file) + const(0, "i64") + call(imports["fd_filestat_set_size"]), failed)))
    code += when(local_get(status), close + local_get(status) + OP["return"])
    return define(5, 4, code + local_get(file) + OP["return"] + OP["end"] + OP["unreachable"])


def _define_open_path(imports, open_name, define):
    """open_path(dir, path, length, kind): core.dir hands over parsed names, checked here again;
    a core.fs path (READ) is a host path, where "." and an empty name stay in place. As
    natively, no file is made from a name with a slash after it."""
    dir_, path, length, kind, current, start, count, next_, last, rest = range(10)
    raw = local_get(kind) + i32(READ) + OP["i32.ge_s"]

    def byte(*indices):
        return local_get(path) + b"".join(local_get(index) + OP["i32.add"] for index in indices) + memory_op("i32.load8_u")

    def dot(offset):
        return (local_get(path) + local_get(start) + OP["i32.add"] + memory_op("i32.load8_u", offset=offset)
                + i32(46) + OP["i32.eq"])

    end = local_get(start) + local_get(count) + OP["i32.add"]
    code = when(raw, when(local_get(length) + OP["i32.eqz"], answer(NOT_FOUND))
                + when(byte() + i32(47) + OP["i32.eq"], answer(DENIED)))
    code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
    code += local_get(start) + local_get(length) + OP["i32.ge_u"] + OP["br_if"] + b"\x01"
    code += when(byte(start) + OP["i32.eqz"], answer(INVALID_PATH))
    code += local_get(start) + i32(1) + OP["i32.add"] + local_set(start)
    code += OP["br"] + b"\x00" + OP["end"] + OP["end"]
    code += i32(0) + local_set(start) + local_get(dir_) + local_set(current)
    code += OP["loop"] + BLOCK_VOID
    code += i32(0) + local_set(count)
    code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
    code += end + local_get(length) + OP["i32.ge_u"] + OP["br_if"] + b"\x01"
    code += byte(start, count) + i32(47) + OP["i32.eq"] + OP["br_if"] + b"\x01"
    code += local_get(count) + i32(1) + OP["i32.add"] + local_set(count)
    code += OP["br"] + b"\x00" + OP["end"] + OP["end"]
    code += end + local_get(length) + OP["i32.ge_u"] + local_set(last)
    here = either(local_get(count), either(equal(count, 1), dot(0), i32(0)), i32(1))
    parent = either(equal(count, 2), dot(0) + dot(1) + OP["i32.and"], i32(0))
    at_end = i32(EXISTS) + i32(IS_DIRECTORY) + equal(kind, NEW) + OP["select"]
    stay = either(raw, either(local_get(last), at_end, local_get(current)), i32(INVALID_PATH))
    code += end + local_set(rest)
    code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
    code += local_get(rest) + local_get(length) + OP["i32.ge_u"] + OP["br_if"] + b"\x01"
    code += byte(rest) + i32(47) + OP["i32.ne"] + OP["br_if"] + b"\x01"
    code += local_get(rest) + i32(1) + OP["i32.add"] + local_set(rest)
    code += OP["br"] + b"\x00" + OP["end"] + OP["end"]
    slashed = (local_get(kind) + i32(WRITE) + OP["i32.ge_s"] + local_get(last) + OP["i32.eqz"] + OP["i32.and"]
               + local_get(rest) + local_get(length) + OP["i32.eq"] + OP["i32.and"])
    opened = (local_get(current) + local_get(path) + local_get(start) + OP["i32.add"] + local_get(count)
              + local_get(kind) + i32(DIRECTORY) + local_get(last) + OP["select"] + local_get(kind) + call(open_name))
    code += either(here, stay, either(parent, i32(DENIED) + i32(INVALID_PATH) + raw + OP["select"],
                                      either(slashed, i32(IS_DIRECTORY), opened))) + local_set(next_)
    code += when(local_get(current) + local_get(dir_) + OP["i32.ne"]
                 + local_get(current) + local_get(next_) + OP["i32.ne"] + OP["i32.and"],
                 local_get(current) + call(imports["fd_close"]) + OP["drop"])
    code += when(local_get(next_) + i32(0) + OP["i32.lt_s"] + local_get(last) + OP["i32.or"], local_get(next_) + OP["return"])
    code += local_get(next_) + local_set(current) + end + i32(1) + OP["i32.add"] + local_set(start)
    code += OP["br"] + b"\x00" + OP["end"] + OP["unreachable"]
    return define(4, 6, code)


def _define_root(imports, base, define):
    """The directory the embedder gave as "." or "/", or -1; no other one stands in for it."""
    file, name = range(2)
    given = i32(base + _GIVEN)
    code = i32(3) + local_set(file) + OP["loop"] + BLOCK_VOID
    code += when(local_get(file) + given + call(imports["fd_prestat_get"]), answer(-1))
    code += when(given + memory_op("i32.load8_u") + OP["i32.eqz"]
                 + given + memory_op("i32.load", offset=4) + i32(1) + OP["i32.eq"] + OP["i32.and"],
                 when(local_get(file) + i32(base + _NAME) + i32(1) + call(imports["fd_prestat_dir_name"]) + OP["i32.eqz"],
                      i32(base + _NAME) + memory_op("i32.load8_u") + local_set(name)
                      + when(equal(name, 46) + equal(name, 47) + OP["i32.or"], local_get(file) + OP["return"])))
    code += local_get(file) + i32(1) + OP["i32.add"] + local_set(file)
    return define(0, 2, code + OP["br"] + b"\x00" + OP["end"] + OP["unreachable"])


def define_dir_list(backend):
    """dir_list(dir, out, capacity) -> full length or -1. fd_readdir fills a buffer with 24-byte
    records (next cookie, inode, name length, type), each before its name, and cuts the last one
    short. Wasmtime looks at every entry of the directory in each call, so a buffer that fills
    grows and the listing starts again: one call that holds it all. Only when there is no memory
    for that do more calls follow. The call fails with noent when an entry goes away before
    Wasmtime looks at it, which a new start mends."""
    base, small = backend.dir_list_scratch
    imports, alloc = backend.wasi_imports, backend.allocator
    dir_, out, capacity, at, used, length, total, entry, i, byte, buffer, size, tries, larger = range(14)
    cookie = 14
    # The size that the listing before this one needed.
    hint = backend.module.declare_global("i32", _LISTING, mutable=True)

    def put(value):
        return when(local_get(total) + local_get(capacity) + OP["i32.lt_u"],
                    local_get(out) + local_get(total) + OP["i32.add"] + value + memory_op("i32.store8")) + (
            local_get(total) + i32(1) + OP["i32.add"] + local_set(total))

    def dot(offset):
        return local_get(entry) + memory_op("i32.load8_u", offset=24 + offset) + i32(46) + OP["i32.eq"]

    release = when(local_get(buffer) + i32(small) + OP["i32.ne"], local_get(buffer) + call(alloc.release))

    def finish(value):
        return (release + i32(_LISTING) + local_get(size) + local_get(used) + i32(_LISTING) + OP["i32.lt_u"] + OP["select"]
                + global_set(hint) + value + OP["return"])

    kind = local_get(entry) + memory_op("i32.load8_u", offset=20) + local_set(byte)
    letter = either(equal(byte, 4), i32(102), either(equal(byte, 3), i32(100), either(equal(byte, 7), i32(108), i32(111))))
    dots = either(equal(length, 1), dot(0), either(equal(length, 2), dot(0) + dot(1) + OP["i32.and"], i32(0)))
    name = (i32(0) + local_set(i) + OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
            + local_get(i) + local_get(length) + OP["i32.ge_u"] + OP["br_if"] + b"\x01"
            + put(local_get(entry) + local_get(i) + OP["i32.add"] + memory_op("i32.load8_u", offset=24))
            + local_get(i) + i32(1) + OP["i32.add"] + local_set(i) + OP["br"] + b"\x00" + OP["end"] + OP["end"])
    code = i32(small) + local_set(buffer) + i32(_LISTING) + local_set(size)
    code += when(global_get(hint) + i32(_LISTING) + OP["i32.ne"],
                 when(global_get(hint) + OP["i64.extend_i32_u"] + call(alloc.allocate) + local_tee(larger),
                      local_get(larger) + local_set(buffer) + global_get(hint) + local_set(size)))
    code += OP["loop"] + BLOCK_VOID  # a new start
    code += i32(0) + local_set(total) + const(0, "i64") + local_set(cookie)
    code += OP["loop"] + BLOCK_VOID
    code += when(local_get(dir_) + local_get(buffer) + local_get(size) + local_get(cookie) + i32(base + _DONE)
                 + call(imports["fd_readdir"]) + local_tee(i),
                 when(equal(i, NOENT) + local_get(tries) + i32(1) + OP["i32.add"] + local_tee(tries) + i32(TRIES)
                      + OP["i32.lt_u"] + OP["i32.and"], OP["br"] + b"\x03") + finish(i32(-1)))
    code += i32(base + _DONE) + memory_op("i32.load") + local_set(used) + i32(0) + local_set(at)
    code += when(local_get(used) + local_get(size) + OP["i32.eq"] + local_get(cookie) + OP["i64.eqz"] + OP["i32.and"],
                 when(local_get(size) + OP["i64.extend_i32_u"] + const(_GROWTH, "i64") + OP["i64.mul"] + call(alloc.allocate)
                      + local_tee(larger),
                      release + local_get(larger) + local_set(buffer) + local_get(size) + i32(_GROWTH) + OP["i32.mul"]
                      + local_set(size) + OP["br"] + b"\x03"))
    code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
    code += local_get(at) + i32(24) + OP["i32.add"] + local_get(used) + OP["i32.gt_u"] + OP["br_if"] + b"\x01"
    code += local_get(buffer) + local_get(at) + OP["i32.add"] + local_tee(entry) + memory_op("i32.load", offset=16) + local_set(length)
    code += local_get(length) + local_get(used) + local_get(at) + OP["i32.sub"] + i32(24) + OP["i32.sub"]
    code += OP["i32.gt_u"] + OP["br_if"] + b"\x01"
    code += local_get(entry) + memory_op("i64.load") + local_set(cookie)
    code += when(dots + OP["i32.eqz"], kind + put(letter) + name + put(i32(0)))
    code += local_get(at) + i32(24) + OP["i32.add"] + local_get(length) + OP["i32.add"] + local_set(at)
    code += OP["br"] + b"\x00" + OP["end"] + OP["end"]
    # A short answer is the end; a full one without a whole record is a name longer than the buffer.
    code += when(local_get(used) + local_get(size) + OP["i32.lt_u"], finish(local_get(total)))
    code += when(local_get(at) + OP["i32.eqz"], finish(i32(-1)))
    code += OP["br"] + b"\x00" + OP["end"] + OP["end"] + OP["unreachable"]
    backend.module.define_function(backend.io_imports["dir_list"], ("i32",) * 11 + ("i64",), code)
