"""core.fs and core.dir over WASI preview 1 for the direct Wasm backend.

The same code as runtime/c/c_wasi_files_runtime.h, statuses included: every path
is opened one name at a time, beneath the directory before it, and no link is
followed, so neither ".." nor a link can leave the directory it starts from. Only a program that reaches a file call gets any of it.
"""
from crank_lang.backends.shared.wasm_binary import (BLOCK_VOID, OP, VALTYPE, call, const, global_get, global_set,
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
_NAME_CALL = (("i32", "i32", "i32"), "i32")
# The WASI calls behind each env import; fd_read and fd_write are always imported.
WASI_FILE_IMPORTS = {
    "path_open": _OPENS,
    "dir_open": _OPENS,
    "dir_create": {**_OPENS, "fd_filestat_set_size": (("i32", "i64"), "i32")},
    "dir_change": {**_OPENS, "path_create_directory": _NAME_CALL, "path_unlink_file": _NAME_CALL, "path_remove_directory": _NAME_CALL},
    "dir_rename": {**_OPENS, "path_rename": (("i32",) * 6, "i32")},
    "dir_mode": _OPENS,
    "dir_list": {"fd_readdir": (("i32", "i32", "i32", "i64", "i32"), "i32")},
    "file_read_at": {"fd_pread": (("i32", "i32", "i32", "i64", "i32"), "i32")},
    "file_close": {"fd_close": _OPENS["fd_close"]},
    "file_sync": {"fd_sync": (("i32",), "i32")},
    "file_modified_ns": {"fd_filestat_get": _OPENS["fd_filestat_get"]},
    "file_size": {"fd_filestat_get": _OPENS["fd_filestat_get"]},
    "file_kind": {"fd_filestat_get": _OPENS["fd_filestat_get"]},
    "file_truncate": {"fd_filestat_set_size": (("i32", "i64"), "i32")},
}
# A program with one of these can change a directory.
CHANGES = {"dir_create", "dir_change", "dir_rename"}

(FAILED, UNAVAILABLE, LINK, NOT_FOUND, DENIED, EXISTS, IS_DIRECTORY, NOT_DIRECTORY, NOT_REGULAR, INVALID_PATH,
 NOT_EMPTY, NOT_GRANTED, NO_SYNC) = range(-1, -14, -1)
# WASI errno to open status (HOST-ABI.md); any other is FAILED.
CAUSES = {44: NOT_FOUND, 2: DENIED, 63: DENIED, 69: DENIED, 76: DENIED, 20: EXISTS, 31: IS_DIRECTORY,
          54: NOT_DIRECTORY, 60: NOT_REGULAR, 25: INVALID_PATH, 37: INVALID_PATH, 32: LINK, 55: NOT_EMPTY}
# A program asks for the rights it uses: without one of CHANGES no directory has the right to
# create, rename or delete.
READ_RIGHTS = 1 << 1 | 1 << 21  # fd_read, fd_filestat_get
WRITE_RIGHTS = 1 << 4 | 1 << 6 | 1 << 21 | 1 << 22  # fd_sync, fd_write, fd_filestat_get, fd_filestat_set_size
LOOK_RIGHTS = 1 << 13 | 1 << 14 | 1 << 18 | 1 << 21  # path_open, fd_readdir, path_filestat_get, fd_filestat_get
# fd_sync, path_create_directory, path_create_file, path_rename_source and _target, path_remove_directory, path_unlink_file
CHANGE_RIGHTS = 1 << 4 | 1 << 9 | 1 << 10 | 1 << 16 | 1 << 17 | 1 << 25 | 1 << 26
SEEK_RIGHT = 1 << 2  # for fd_pread, and node:wasi wants it of the directory a file is opened for writing in
TRIES = 16  # how often to start again when another program changes the tree in between
EXIST, ISDIR, NOENT, NOTEMPTY, PERM = 20, 31, 44, 55, 63
# What the last name of a path opens as: FILE is a regular file or any other that is no directory,
# WRITE empties what is there, APPEND keeps it, PARENT leaves the name and answers the folder that holds it.
DIRECTORY, REGULAR, FILE, WRITE, APPEND, NEW, PARENT = range(7)
_LISTING = 4096  # bytes of the first fd_readdir
_GROWTH = 16
# Scratch offsets: an opened descriptor, the filestats of a name and of what it opened as,
# a prestat, one name byte, an iovec and its count.
_FD, _NAMED, _OPENED, _GIVEN, _NAME, _IOV, _DONE, _SCRATCH = 0, 8, 72, 136, 144, 152, 160, 168
_GIVEN_NAME = 1024  # bytes for the name of a directory that the host gives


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
    if not any(name in WASI_FILE_IMPORTS or name.startswith("file_") for name in needed):
        return {}
    base = backend.pool_end = (backend.pool_end + 7) & ~7
    backend.pool_end += _SCRATCH
    imports, functions = backend.wasi_imports, {}

    def define(params, locals_, code):
        index = backend.module.declare_function(("i32",) * params, "i32")
        backend.module.define_function(index, ("i32",) * locals_, code)
        return index

    changes = bool(needed & CHANGES)
    if needed & ({"path_open", "dir_open", "dir_mode"} | CHANGES):
        open_name, refusal = _define_open_name(imports, base, changes, READ_RIGHTS | (SEEK_RIGHT if "file_read_at" in needed else 0), define)
        open_path = _define_open_path(imports, base, open_name, define)
        start = _define_start(imports, base, define)
    if "path_open" in needed:
        names = backend.pool_end
        backend.pool_end += _GIVEN_NAME
        functions["path_open"] = _define_path_open(imports, base, names, open_path, start, define)

    def beneath(handle, into, *path_and_kind, raw=i32(0)):
        """open_path from the directory that handle is, whose descriptor stays in into."""
        return (when(local_get(handle) + call(start) + local_tee(into) + i32(0) + OP["i32.lt_s"], answer(UNAVAILABLE))
                + local_get(into) + b"".join(path_and_kind) + raw + call(open_path))

    if "dir_open" in needed:
        handle, path, length, directory, at = range(5)
        # An empty path opens the directory itself, afresh, so that closing it leaves the one of the embedder open.
        functions["dir_open"] = define(4, 1, beneath(
            handle, at, local_get(path), local_get(length), i32(DIRECTORY) + i32(REGULAR) + local_get(directory) + OP["select"],
            raw=local_get(directory) + local_get(length) + OP["i32.eqz"] + OP["i32.and"]))
    if "dir_create" in needed:
        handle, path, length, how, at = range(5)
        kind = i32(APPEND) + i32(NEW) + equal(how, 2) + OP["select"] + i32(WRITE) + local_get(how) + OP["select"]
        functions["dir_create"] = define(4, 1, beneath(handle, at, local_get(path), local_get(length), kind))
    if needed & {"dir_change", "dir_rename", "dir_mode"}:
        status_of = define(1, 0, when(local_get(0) + OP["i32.eqz"], answer(0)) + _causes(0) + i32(FAILED))
        # Where the last name of a parsed path starts.
        last_of = define(2, 0, (
            OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID + local_get(1) + OP["i32.eqz"] + OP["br_if"] + b"\x01"
            + local_get(0) + local_get(1) + OP["i32.add"] + i32(1) + OP["i32.sub"] + memory_op("i32.load8_u")
            + i32(47) + OP["i32.eq"] + OP["br_if"] + b"\x01"
            + local_get(1) + i32(1) + OP["i32.sub"] + local_set(1) + OP["br"] + b"\x00" + OP["end"] + OP["end"] + local_get(1)))

        def parent(handle, at, path, length, folder):
            return (beneath(handle, at, local_get(path), local_get(length), i32(PARENT)) + local_set(folder))

        def name_of(path, length, last):
            return (local_get(path) + local_get(path) + local_get(length) + call(last_of) + local_tee(last) + OP["i32.add"]
                    + local_get(length) + local_get(last) + OP["i32.sub"])

        def leave(folder, at):
            return when(local_get(folder) + local_get(at) + OP["i32.ne"], local_get(folder) + call(imports["fd_close"]) + OP["drop"])
    if "dir_change" in needed:
        handle, path, length, change, at, folder, last, cause = range(8)

        def act(name): return local_get(folder) + name_of(path, length, last) + call(imports[name])
        functions["dir_change"] = define(4, 4, (
            parent(handle, at, path, length, folder)
            + when(local_get(folder) + i32(0) + OP["i32.lt_s"], local_get(folder) + OP["return"])
            + either(equal(change, 0), act("path_create_directory"),
                     either(equal(change, 1), act("path_unlink_file"), act("path_remove_directory"))) + local_set(cause)
            # A POSIX host may report PERM for unlink(directory). Check only
            # the final name, without following a link. Keep PERM on lookup failure.
            + when(equal(change, 1) + equal(cause, PERM) + OP["i32.and"],
                   when(local_get(folder) + i32(0) + name_of(path, length, last) + i32(base + _NAMED)
                        + call(imports["path_filestat_get"]) + OP["i32.eqz"],
                        when(i32(base + _NAMED) + memory_op("i32.load8_u", offset=16) + i32(3) + OP["i32.eq"],
                             i32(ISDIR) + local_set(cause))))
            + when(equal(change, 2) + equal(cause, EXIST) + OP["i32.and"], i32(NOTEMPTY) + local_set(cause))
            + leave(folder, at) + local_get(cause) + call(status_of)))
    if "dir_mode" in needed:
        # WASI tells no permission bits and sets none, so a regular file has 0.
        handle, path, length, at, folder, last, cause = range(7)
        functions["dir_mode"] = define(3, 4, (
            parent(handle, at, path, length, folder)
            + when(local_get(folder) + i32(0) + OP["i32.lt_s"], local_get(folder) + OP["return"])
            + local_get(folder) + i32(0) + name_of(path, length, last) + i32(base + _NAMED)
            + call(imports["path_filestat_get"]) + local_set(cause) + leave(folder, at)
            + when(local_get(cause), local_get(cause) + call(status_of) + OP["return"])
            + i32(WRITE) + i32(base + _NAMED) + memory_op("i32.load8_u", offset=16) + call(refusal)))
    if "dir_rename" in needed:
        handle, path, length, new, new_length, at, source, target, last, cause = range(10)
        functions["dir_rename"] = define(5, 5, (
            parent(handle, at, path, length, source)
            + when(local_get(source) + i32(0) + OP["i32.lt_s"], local_get(source) + OP["return"])
            + parent(handle, at, new, new_length, target)
            + when(local_get(target) + i32(0) + OP["i32.lt_s"], leave(source, at) + local_get(target) + OP["return"])
            + local_get(source) + name_of(path, length, last) + local_get(target) + name_of(new, new_length, last)
            + call(imports["path_rename"]) + local_set(cause)
            + when(equal(cause, EXIST), i32(NOTEMPTY) + local_set(cause))
            + leave(source, at) + leave(target, at) + local_get(cause) + call(status_of)))
    if "file_read" in needed:
        file, data, capacity = range(3)
        functions["file_read"] = define(3, 0, (
            i32(base + _IOV) + local_get(data) + memory_op("i32.store")
            + i32(base + _IOV) + local_get(capacity) + memory_op("i32.store", offset=4)
            + when(local_get(file) + i32(base + _IOV) + i32(1) + i32(base + _DONE) + call(imports["fd_read"]), answer(-1))
            + i32(base + _DONE) + memory_op("i32.load")))
    if "file_read_at" in needed:
        file, data, capacity, at = range(4)
        index = functions["file_read_at"] = backend.module.declare_function(("i32", "i32", "i32", "i64"), "i32")
        backend.module.define_function(index, (), (
            i32(base + _IOV) + local_get(data) + memory_op("i32.store")
            + i32(base + _IOV) + local_get(capacity) + memory_op("i32.store", offset=4)
            + when(local_get(at) + const(0, "i64") + OP["i64.lt_s"], answer(-1))
            + when(local_get(file) + i32(base + _IOV) + i32(1) + local_get(at) + i32(base + _DONE) + call(imports["fd_pread"]), answer(-1))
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
    if "file_sync" in needed:
        # Wasmtime syncs files but no directory: badf, for a handle that is open. node:wasi on Windows: perm.
        cause = 1
        functions["file_sync"] = define(1, 1, (
            local_get(0) + call(imports["fd_sync"]) + local_set(cause)
            + b"".join(when(equal(cause, errno), answer(NO_SYNC)) for errno in (8, 63))
            + i32(FAILED) + i32(0) + local_get(cause) + OP["select"]))
    if "file_modified_ns" in needed:
        file, out, capacity, cause = range(4)
        nanos = i32(base + _OPENED) + memory_op("i64.load", offset=48)
        functions["file_modified_ns"] = define(3, 1, (
            when(local_get(file) + i32(0) + OP["i32.lt_s"], answer(FAILED))
            + when(local_get(capacity) + i32(8) + OP["i32.lt_u"], answer(FAILED))
            + local_get(file) + i32(base + _OPENED) + call(imports["fd_filestat_get"]) + local_set(cause)
            + b"".join(when(equal(cause, errno), answer(DENIED)) for errno in (2, 63, 69, 76))
            + b"".join(when(equal(cause, errno), answer(UNAVAILABLE)) for errno in (52, 58, 61))
            + when(local_get(cause), answer(FAILED))
            + when(i32(base + _OPENED) + memory_op("i32.load8_u", offset=16)
                   + i32(4) + OP["i32.ne"], answer(UNAVAILABLE))
            + when(nanos + const(0, "i64") + OP["i64.lt_s"], answer(UNAVAILABLE))
            + local_get(out) + nanos + memory_op("i64.store") + i32(0)))
    if "file_size" in needed:
        # The size field of the filestat, at byte 32; any failure is FAILED.
        index = functions["file_size"] = backend.module.declare_function(("i32",), "i64")
        backend.module.define_function(index, (), (
            local_get(0) + i32(base + _OPENED) + call(imports["fd_filestat_get"]) + OP["if"] + BLOCK_VOID
            + const(FAILED, "i64") + OP["return"] + OP["end"]
            + i32(base + _OPENED) + memory_op("i64.load", offset=32)))
    if "file_kind" in needed:
        file, cause, type_ = range(3)
        functions["file_kind"] = define(1, 2, (
            when(local_get(file) + i32(0) + OP["i32.lt_s"], answer(FAILED))
            + local_get(file) + i32(base + _OPENED) + call(imports["fd_filestat_get"]) + local_set(cause)
            + b"".join(when(equal(cause, errno), answer(DENIED)) for errno in (2, 63, 69, 76))
            + b"".join(when(equal(cause, errno), answer(UNAVAILABLE)) for errno in (52, 58))
            + when(local_get(cause), answer(FAILED))
            + i32(base + _OPENED) + memory_op("i32.load8_u", offset=16) + local_set(type_)
            + when(equal(type_, 4), answer(0))
            + i32(1) + i32(UNAVAILABLE) + local_get(type_) + i32(1) + OP["i32.ge_u"]
            + local_get(type_) + i32(7) + OP["i32.le_u"] + OP["i32.and"] + OP["select"]))
    if "file_truncate" in needed:
        index = functions["file_truncate"] = backend.module.declare_function(("i32", "i64"), "i32")
        backend.module.define_function(index, (), (
            when(local_get(1) + const(0, "i64") + OP["i64.lt_s"], answer(FAILED))
            + i32(FAILED) + i32(0) + local_get(0) + local_get(1) + call(imports["fd_filestat_set_size"]) + OP["select"]))
    return functions


def _causes(index):
    """Return the status for the WASI errno in a local, if it has one of its own."""
    return b"".join(when(equal(index, errno), answer(status)) for errno, status in CAUSES.items())


def _define_open_name(imports, base, changes, read_rights, define):
    """open_name(dir, name, count, kind): one name beneath dir. The look before names the cause,
    and keeps Wasmtime from waiting for the writer of a FIFO. The name can change after it, and
    node:wasi follows a link even without symlink_follow. So only excl, which follows none,
    makes a file, what opened must also be what the name itself is, and only then is a file
    truncated."""
    # refusal(kind, type): why a name of this type cannot open as kind, or 0.
    directory = equal(0, DIRECTORY)
    refusal = define(2, 0, (
        when(local_get(1) + i32(0) + OP["i32.lt_s"], answer(0))
        + when(equal(0, NEW), answer(EXISTS))
        + when(equal(1, 7), answer(LINK))
        + when(directory, i32(0) + i32(NOT_DIRECTORY) + equal(1, 3) + OP["select"] + OP["return"])
        + when(equal(1, 3), answer(IS_DIRECTORY))
        + i32(NOT_REGULAR) + i32(0) + local_get(0) + i32(FILE) + OP["i32.ne"] + local_get(1) + i32(4) + OP["i32.ne"] + OP["i32.and"] + OP["select"]))
    dir_, name, count, kind, cause, type_, status, tries = range(8)
    file = cause  # the descriptor, once the open worked
    directory = equal(kind, DIRECTORY)
    # The type of the name itself, links not followed, or -1.
    look = either(local_get(dir_) + i32(0) + local_get(name) + local_get(count) + i32(base + _NAMED)
                  + call(imports["path_filestat_get"]), i32(-1), i32(base + _NAMED) + memory_op("i32.load8_u", offset=16))

    def differs(offset):
        return (i32(base + _NAMED) + memory_op("i64.load", offset=offset)
                + i32(base + _OPENED) + memory_op("i64.load", offset=offset) + OP["i64.ne"])

    def i64(value): return const(value, "i64")

    old = equal(kind, WRITE) + equal(kind, APPEND) + OP["i32.or"]
    make = equal(kind, NEW) + old + local_get(type_) + i32(0) + OP["i32.lt_s"] + OP["i32.and"] + OP["i32.or"]
    below = LOOK_RIGHTS | (CHANGE_RIGHTS if changes else 0)
    code = OP["loop"] + BLOCK_VOID
    code += when(local_get(kind) + look + local_tee(type_) + call(refusal) + local_tee(status), local_get(status) + OP["return"])
    code += local_get(dir_) + i32(0) + local_get(name) + local_get(count)
    code += either(directory, i32(2), either(make, i32(1 | 4), i32(0)))  # directory; creat and excl
    code += either(directory, i64(below), either(local_get(kind) + i32(WRITE) + OP["i32.ge_s"], i64(WRITE_RIGHTS), i64(read_rights), "i64"), "i64")
    code += i64(below | read_rights | (WRITE_RIGHTS | SEEK_RIGHT if changes else 0)) + i64(0) + directory + OP["select"]
    code += i32(4) + i32(1) + i32(0) + equal(kind, APPEND) + OP["select"] + equal(kind, REGULAR) + OP["select"]  # nonblock, append
    code += i32(base + _FD) + call(imports["path_open"]) + local_set(cause)
    # Directly in a when of the loop.
    look_again = (when(local_get(tries) + i32(1) + OP["i32.add"] + local_tee(tries) + i32(TRIES) + OP["i32.lt_u"], OP["br"] + b"\x02")
                  + answer(FAILED))
    # The name was made or removed since the look.
    moved = local_get(cause) + i32(EXIST) + i32(NOENT) + make + OP["select"] + OP["i32.eq"]
    code += when(old + moved + OP["i32.and"], look_again)
    code += when(local_get(cause), _causes(cause) + answer(FAILED))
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
        code += when(local_get(status) + OP["i32.eqz"] + equal(kind, WRITE) + OP["i32.and"],
                     when(i32(base + _OPENED) + memory_op("i64.load", offset=32) + OP["i64.eqz"] + OP["i32.eqz"],
                          when(local_get(file) + i64(0) + call(imports["fd_filestat_set_size"]), failed)))
    code += when(local_get(status), close + local_get(status) + OP["return"])
    return define(4, 4, code + local_get(file) + OP["return"] + OP["end"] + OP["unreachable"]), refusal


def _define_open_path(imports, base, open_name, define):
    """open_path(dir, path, length, kind, raw): core.dir hands over parsed names, checked here again.
    In a path of the host (raw) "." and an empty name stay in place; ".." is refused, because what
    is above can be outside of what the host gave."""
    dir_, path, length, kind, raw, current, start, count, next_, last = range(10)

    def byte(*indices):
        return local_get(path) + b"".join(local_get(index) + OP["i32.add"] for index in indices) + memory_op("i32.load8_u")

    def dot(offset):
        return (local_get(path) + local_get(start) + OP["i32.add"] + memory_op("i32.load8_u", offset=offset)
                + i32(46) + OP["i32.eq"])

    end = local_get(start) + local_get(count) + OP["i32.add"]
    code = OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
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
    itself = (i32(base + _NAME) + i32(46) + memory_op("i32.store8")
              + local_get(current) + i32(base + _NAME) + i32(1) + i32(DIRECTORY) + call(open_name))
    stay = either(local_get(raw), either(local_get(last), either(equal(kind, DIRECTORY), itself, i32(IS_DIRECTORY)), local_get(current)),
                  i32(INVALID_PATH))
    opened = (local_get(current) + local_get(path) + local_get(start) + OP["i32.add"] + local_get(count)
              + local_get(kind) + i32(DIRECTORY) + local_get(last) + OP["select"] + call(open_name))
    code += either(here, stay, either(parent, i32(NOT_GRANTED) + i32(INVALID_PATH) + local_get(raw) + OP["select"],
                                      either(local_get(last) + equal(kind, PARENT) + OP["i32.and"], local_get(current), opened))) + local_set(next_)
    code += when(local_get(current) + local_get(dir_) + OP["i32.ne"]
                 + local_get(current) + local_get(next_) + OP["i32.ne"] + OP["i32.and"],
                 local_get(current) + call(imports["fd_close"]) + OP["drop"])
    code += when(local_get(next_) + i32(0) + OP["i32.lt_s"] + local_get(last) + OP["i32.or"], local_get(next_) + OP["return"])
    code += local_get(next_) + local_set(current) + end + i32(1) + OP["i32.add"] + local_set(start)
    code += OP["br"] + b"\x00" + OP["end"] + OP["unreachable"]
    return define(5, 5, code)


def _define_start(imports, base, define):
    """start(dir): dir itself, or for -1 the directory the embedder gave as "." or "/"; no other one
    stands in for it. -1 without one."""
    dir_, file, name = range(3)
    given = i32(base + _GIVEN)
    code = when(local_get(dir_) + i32(0) + OP["i32.ge_s"], local_get(dir_) + OP["return"])
    code += i32(3) + local_set(file) + OP["loop"] + BLOCK_VOID
    code += when(local_get(file) + given + call(imports["fd_prestat_get"]), answer(-1))
    code += when(given + memory_op("i32.load8_u") + OP["i32.eqz"]
                 + given + memory_op("i32.load", offset=4) + i32(1) + OP["i32.eq"] + OP["i32.and"],
                 when(local_get(file) + i32(base + _NAME) + i32(1) + call(imports["fd_prestat_dir_name"]) + OP["i32.eqz"],
                      i32(base + _NAME) + memory_op("i32.load8_u") + local_set(name)
                      + when(equal(name, 46) + equal(name, 47) + OP["i32.or"], local_get(file) + OP["return"])))
    code += local_get(file) + i32(1) + OP["i32.add"] + local_set(file)
    return define(1, 2, code + OP["br"] + b"\x00" + OP["end"] + OP["unreachable"])


def _define_path_open(imports, base, names, open_path, start, define):
    """path_open(path, length, directory): beneath the longest directory that the host gave and that holds the path."""
    def at(address, index, offset=0): return address + local_get(index) + OP["i32.add"] + memory_op("i32.load8_u", offset=offset)
    path, length, name, count, here, from_ = range(6)
    text, given = local_get(path), local_get(name)

    def add(index, value): return local_get(index) + value + OP["i32.add"] + local_set(index)

    def skip(address, index, end):
        """Pass over each "./" and a "." at the end."""
        single = either(local_get(index) + i32(1) + OP["i32.add"] + local_get(end) + OP["i32.eq"], i32(1),
                        at(address, index, 1) + i32(47) + OP["i32.eq"])
        return (OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
                + local_get(index) + local_get(end) + OP["i32.ge_u"] + OP["br_if"] + b"\x01"
                + at(address, index) + i32(46) + OP["i32.ne"] + OP["br_if"] + b"\x01"
                + single + OP["i32.eqz"] + OP["br_if"] + b"\x01"
                + add(index, i32(1)) + add(index, local_get(index) + local_get(end) + OP["i32.lt_u"])
                + OP["br"] + b"\x00" + OP["end"] + OP["end"])

    def slash(address, index, offset=0): return at(address, index, offset) + i32(47) + OP["i32.eq"]
    # within(path, length, name, count): how many bytes of path name this directory, or -1. "./" before either counts for nothing.
    within = define(4, 2, (
        when(text + memory_op("i32.load8_u") + i32(47) + OP["i32.eq"]
             + either(local_get(count), given + memory_op("i32.load8_u") + i32(47) + OP["i32.eq"], i32(0)) + OP["i32.ne"], answer(-1))
        + skip(text, here, length) + skip(given, from_, count)
        + OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
        + local_get(count) + local_get(from_) + OP["i32.le_u"] + OP["br_if"] + b"\x01"
        + given + local_get(count) + OP["i32.add"] + i32(1) + OP["i32.sub"] + memory_op("i32.load8_u") + i32(47) + OP["i32.ne"]
        + OP["br_if"] + b"\x01" + add(count, i32(-1)) + OP["br"] + b"\x00" + OP["end"] + OP["end"]
        + OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
        + local_get(from_) + local_get(count) + OP["i32.ge_u"] + OP["br_if"] + b"\x01"
        + when(local_get(here) + local_get(length) + OP["i32.ge_u"], answer(-1))
        + when(at(text, here) + at(given, from_) + OP["i32.ne"], answer(-1))
        + add(here, i32(1)) + add(from_, i32(1)) + OP["br"] + b"\x00" + OP["end"] + OP["end"]
        + when(either(local_get(here), local_get(here) + local_get(length) + OP["i32.lt_u"], i32(0)),
               when(text + local_get(here) + OP["i32.add"] + i32(1) + OP["i32.sub"] + memory_op("i32.load8_u") + i32(47) + OP["i32.ne"]
                    + slash(text, here) + OP["i32.eqz"] + OP["i32.and"], answer(-1)))
        + local_get(here)))
    path, length, directory, file, best, used, found = range(7)
    given = i32(base + _GIVEN)
    size = given + memory_op("i32.load", offset=4)
    code = when(local_get(length) + OP["i32.eqz"], answer(NOT_FOUND))
    code += i32(3) + local_set(file) + i32(-1) + local_set(best) + i32(-1) + local_set(used)
    code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
    code += local_get(file) + given + call(imports["fd_prestat_get"]) + OP["br_if"] + b"\x01"
    code += when(given + memory_op("i32.load8_u") + OP["i32.eqz"] + size + i32(_GIVEN_NAME) + OP["i32.le_u"] + OP["i32.and"],
                 when(local_get(file) + i32(names) + size + call(imports["fd_prestat_dir_name"]) + OP["i32.eqz"],
                      when(local_get(path) + local_get(length) + i32(names) + size + call(within) + local_tee(found)
                           + local_get(used) + OP["i32.gt_s"],
                           local_get(file) + local_set(best) + local_get(found) + local_set(used))))
    code += local_get(file) + i32(1) + OP["i32.add"] + local_set(file) + OP["br"] + b"\x00" + OP["end"] + OP["end"]
    # A host that gives its directory as "/" alone gives the working directory too.
    code += when(local_get(best) + i32(0) + OP["i32.lt_s"],
                 when(local_get(path) + memory_op("i32.load8_u") + i32(47) + OP["i32.ne"],
                      i32(-1) + call(start) + local_set(best) + i32(0) + local_set(used)))
    code += when(local_get(best) + i32(0) + OP["i32.lt_s"], answer(NOT_GRANTED))
    code += local_get(best) + local_get(path) + local_get(used) + OP["i32.add"] + local_get(length) + local_get(used) + OP["i32.sub"]
    code += i32(DIRECTORY) + i32(FILE) + local_get(directory) + OP["select"] + i32(1) + call(open_path)
    return define(3, 4, code)


def define_dir_list(backend):
    """dir_list(dir, out, capacity) -> full length or a negative status. fd_readdir fills a buffer with 24-byte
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
                      + OP["i32.lt_u"] + OP["i32.and"], OP["br"] + b"\x03")
                 + finish(either(equal(i, 52) + equal(i, 58) + OP["i32.or"], i32(UNAVAILABLE),
                                 either(equal(i, 2) + equal(i, 63) + OP["i32.or"]
                                        + equal(i, 69) + OP["i32.or"] + equal(i, 76) + OP["i32.or"],
                                        i32(DENIED), i32(FAILED)))))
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
