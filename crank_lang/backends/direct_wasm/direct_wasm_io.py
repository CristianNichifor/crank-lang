"""Private direct-Wasm helpers for synchronous host IO."""
from crank_lang.frontend.error_handlers import failure_code, shown_name
from crank_lang.frontend.frontend import HOST_FILE_INTRINSICS, HOST_NETWORK_GRANT_INTRINSICS, HOST_NETWORK_SERVE, Ty, VOID
from crank_lang.backends.direct_wasm.wasm_abi import SCALARS
from crank_lang.backends.shared.backend_layouts import niche_tag
from crank_lang.backends.direct_wasm.wasm_allocator import CAP
from crank_lang.backends.shared.wasm_binary import (BLOCK_VOID, OP, call, const, local_get, local_set,
                         local_tee, memory_copy, memory_fill, memory_op, uleb, global_get, global_set)


IMPORTS = {
    "write": (("i32", "i32"), None),
    "number": (("f64", "i32"), None),
    "integer": (("i64", "i32"), None),
    "read": (("i32", "i32"), "i32"),
    "random_fill": (("i32", "i32"), "i32"),
    "net_grant_claim": (("i32",), "i32"),
    "net_grant_close": (("i32",), "i32"),
    "net_grant_wait": (("i32", "i32"), "i32"),
    "net_grant_read": (("i32", "i32", "i32"), "i32"),
    "net_grant_write": (("i32", "i32", "i32"), "i32"),
    "net_take": ((), "i32"),
    "net_read": (("i32", "i32"), "i32"),
    "net_write": (("i32", "i32"), "i32"),
    "net_read_cancel": (("i32", "i32", "i64"), "i32"),
    "net_write_cancel": (("i32", "i32", "i64"), "i32"),
    "net_close": (("i32",), "i32"),
    "write_bytes": (("i32", "i32"), "i32"),
    "monotonic_ns": ((), "i64"),
    "wall_ns": ((), "i64"),
    "sleep_ns": (("i64",), None),
    "write_error": (("i32", "i32"), "i32"),
    "path_open": (("i32", "i32", "i32"), "i32"),
    "file_modified_ns": (("i32", "i32", "i32"), "i32"),
    "file_read": (("i32", "i32", "i32"), "i32"),
    "file_read_at": (("i32", "i32", "i32", "i64"), "i32"),
    "file_write": (("i32", "i32", "i32"), "i32"),
    "file_close": (("i32",), "i32"),
    "file_sync": (("i32",), "i32"),
    "file_size": (("i32",), "i64"),
    "file_kind": (("i32",), "i32"),
    "file_truncate": (("i32", "i64"), "i32"),
    "dir_create": (("i32", "i32", "i32", "i32"), "i32"),
    "dir_change": (("i32", "i32", "i32", "i32"), "i32"),
    "dir_rename": (("i32", "i32", "i32", "i32", "i32"), "i32"),
    "dir_mode": (("i32", "i32", "i32"), "i32"),
    "dir_open": (("i32", "i32", "i32", "i32"), "i32"),
    "dir_list": (("i32", "i32", "i32"), "i32"),
    "args": (("i32", "i32"), "i32"),
    "env": (("i32", "i32", "i32", "i32"), "i32"),
}
CANCEL_IMPORTS = {
    "host_file_read_cancel": ("file_read_cancel", "file_read", ("i32", "i32", "i32", "i64")),
    "host_file_read_at_cancel": ("file_read_at_cancel", "file_read_at", ("i32", "i32", "i32", "i64", "i64")),
    "host_file_write_cancel": ("file_write_cancel", "file_write", ("i32", "i32", "i32", "i64")),
    "host_stdin_read_cancel": ("read_cancel", "read", ("i32", "i32", "i64")),
    "host_stream_write_cancel": ("stream_write_cancel", None, ("i32", "i32", "i32", "i64")),
}
IMPORTS.update({name: (params, "i32") for name, _, params in CANCEL_IMPORTS.values()})
OS_QUERIES = {"os.args": "args", "os.env": "env"}
# The env import behind each handle primitive of core.fs, core.dir, core.io and core.net.
FILE_IMPORTS = {
    "host_net_take": "net_take",
    "host_net_read": "net_read",
    "host_net_write": "net_write",
    "host_net_read_cancel": "net_read_cancel",
    "host_net_write_cancel": "net_write_cancel",
    "host_net_close": "net_close",
    "host_path_open": "path_open",
    "host_file_modified_ns": "file_modified_ns",
    "host_file_read": "file_read",
    "host_file_read_at": "file_read_at",
    "host_file_write": "file_write",
    "host_file_close": "file_close",
    "host_file_sync": "file_sync",
    "host_file_size": "file_size",
    "host_file_kind": "file_kind",
    "host_file_truncate": "file_truncate",
    "host_dir_create": "dir_create",
    "host_dir_change": "dir_change",
    "host_dir_rename": "dir_rename",
    "host_dir_mode": "dir_mode",
    "allocator_read_file": "file_read",
    "host_stdin_read": "read",
    "host_dir_open": "dir_open",
    "host_dir_open_file": "dir_open",
    "host_dir_list": "dir_list",
}
OS_MESSAGES = ("environment variable not set", "host query failed", "allocation failed")
OS_QUERY_ATTEMPTS = 3


def read_key(name, node, args):
    """What a read-all helper depends on: file or stdin, the result type and the codes
    that core.io or core.fs give the two failures."""
    ty = node.attrs["resolved"]
    return name == "allocator_read_file", ty, tuple(cause.attrs["tag"] for cause in args[-2:])


def install_io_imports(backend):
    needed = set()
    printed = {}
    main = backend.ir.functions.get("main")
    if main and main.attrs["return"].name == "error":
        needed.add("write")

    def visit(ty, node):
        if ty in printed:
            return
        printed[ty] = node
        if ty.name in {"f32", "f64"}:
            needed.add("number")
        elif ty.name in SCALARS and ty.name != "bool":
            needed.add("integer")
        elif ty.name in {"array", "slice", "buffer"}:
            visit(ty.elem, node)
        elif ty.name in backend.ir.records:
            for field in backend.ir.records[ty.name].children:
                if field.attrs["type"] != VOID:
                    visit(field.attrs["type"], node)

    for name, node, args in backend.io_calls:
        if name == "print":
            needed.add("write")
            backend.intern_string("\n", node)
            if len(args) > 1:
                backend.intern_string(" ", node)
            for arg in args:
                visit(arg.attrs["resolved"], node)
        elif name in {"read_stdin", "allocator_read_stdin"}:
            needed.add("read")
        elif name == "host_random_fill":
            needed.add("random_fill")
        elif name == "__time_monotonic_ns":
            needed.add("monotonic_ns")
        elif name == "__time_wall_ns":
            needed.add("wall_ns")
        elif name == "__time_sleep_ns":
            needed.add("sleep_ns")
        elif name in CANCEL_IMPORTS:
            interruptible, ordinary, _ = CANCEL_IMPORTS[name]
            if getattr(backend, "worker_io", False):
                needed.add(interruptible)
            elif ordinary is not None:
                needed.add(ordinary)
            else:
                needed.update(("write_bytes", "write_error"))
        elif name in HOST_NETWORK_GRANT_INTRINSICS and (getattr(backend, "worker_network", False) == "slots"
                                                      or getattr(backend, "wasi_socket", False) == "grants"):
            needed.add(name[5:])
        elif name in FILE_IMPORTS:
            needed.add(FILE_IMPORTS[name])
        elif name in {"write_stdout", "write_stderr"}:
            needed.add("write_bytes" if name == "write_stdout" else "write_error")
            backend.intern_string("output write failed", node)
        elif name in OS_QUERIES:
            needed.add(OS_QUERIES[name])
            for message in OS_MESSAGES:
                backend.intern_string(message, node)

    floats = sorted(int(ty.name[1:]) for ty in printed if ty.name in {"f32", "f64"})
    # A build that can recompile (crank build) prints floats with the compiled
    # core/format_float on every host, so no Direct Wasm module needs a host
    # formatter; WASI hosts have none, so --wasi always does.
    compiled = backend.float_formatter is not None or backend.can_recompile or getattr(backend, "wasi", False)
    if floats and compiled:
        if backend.float_formatter is None:
            from crank_lang.backends.direct_wasm.direct_wasm import FloatFormatterRequired
            raise FloatFormatterRequired()
        # Floats print through the compiled core/format_float, not a host import.
        needed.discard("number")

    if getattr(backend, "wasi", False):
        from crank_lang.backends.direct_wasm.wasi_files import import_wasi_files
        from crank_lang.backends.direct_wasm.wasi_net import SOCKET_OPS, import_wasi_net, install_wasi_net
        from crank_lang.backends.direct_wasm.wasi_os import import_wasi_os
        from crank_lang.backends.shared.wasi_target import install_wasi_io
        backend.wasi_os_needed = needed & {"args", "env"}
        import_wasi_os(backend, backend.wasi_os_needed)
        import_wasi_files(backend, needed)
        import_wasi_net(backend, needed)
        backend.io_imports = install_wasi_io(backend, needed - SOCKET_OPS, main or backend.io_calls[0][1])
        backend.io_imports.update(install_wasi_net(backend, needed))
    else:
        backend.io_imports = {name: backend.module.import_function("env", name, *signature)
                              for name, signature in IMPORTS.items() if name in needed}
    if "write" in needed:
        backend.write_import = backend.io_imports["write"]
    if floats and compiled:
        # After the imports: Wasm numbers imported functions first.
        declare_float_writers(backend, floats, main or backend.io_calls[0][1])

    # Build printers while their punctuation can still enter the static pool.
    backend.printers = {
        ty: backend.module.declare_function((SCALARS.get(ty.name, "i32"),), None)
        for ty in printed
    }
    for ty, node in printed.items():
        locals_, code = printer(backend, ty, node)
        backend.module.define_function(backend.printers[ty], locals_, code)


def declare_float_writers(backend, widths, node):
    """Reserve one writer per printed float width: writer(bits) prints its text.

    Bodies come later (define_float_writers), once the formatter's function
    index is known. The Buffer(u8) header and its FLOAT_TEXT_CAPACITY bytes
    live in static data, which is safe because printing never re-enters
    itself, and keeps float output free of allocation.
    """
    base, _ = backend.intern_string("\0" * (24 + FLOAT_TEXT_CAPACITY + 8) + "uni-float-text", node)
    backend.float_buffer = (base + 7) & ~7
    backend.float_writers = {
        width: backend.module.declare_function(("i64" if width == 64 else "i32",), None)
        for width in widths
    }


# The longest shortest-round-trip text is 24 bytes ("-2.2250738585072014e-308").
FLOAT_TEXT_CAPACITY = 32


def define_float_writers(backend):
    buffer = backend.layouts.layout(Ty("buffer", Ty("u8")), "wasm32")
    data, length, capacity = (buffer.offset(field) for field in ("data", "len", "capacity"))
    base = const(backend.float_buffer, "i32")
    text = const(backend.float_buffer + buffer.size, "i32")
    for width, index in backend.float_writers.items():
        name = backend.float_formatter[f"append_f{width}_bits"]
        params, result = backend.signature(backend.ir.functions[name])
        if params != ("i32", "i64" if width == 64 else "i32") or result != "i32":
            raise AssertionError(f"{name} lost its internal-result ABI: {params} -> {result}")
        code = (base + text + memory_op("i32.store", offset=data)
                + base + const(0, "i64") + memory_op("i64.store", offset=length)
                + base + const(FLOAT_TEXT_CAPACITY, "i64") + memory_op("i64.store", offset=capacity)
                + base + local_get(0) + call(backend.functions[name])
                # Only a full buffer fails, which the capacity rules out.
                + OP["if"] + BLOCK_VOID + OP["unreachable"] + OP["end"]
                + text + base + memory_op("i64.load", offset=length) + OP["i32.wrap_i64"]
                + call(backend.write_import))
        backend.module.define_function(index, (), code)


def text_write(backend, text, node):
    ptr, length = backend.intern_string(text, node)
    return const(ptr, "i32") + const(length, "i32") + call(backend.write_import)


def printer(backend, ty, node):
    from crank_lang.backends.direct_wasm.direct_wasm_memory import add_offset, load

    value = local_get(0)
    layout = backend.layouts.layout(ty, "wasm32")

    def text(fragment):
        return text_write(backend, fragment, node)

    def at(address, field_ty):
        if field_ty.name in SCALARS:
            address += load(field_ty)
        return address + call(backend.printers[field_ty])

    if ty.name == "str":
        code = value + memory_op("i32.load", offset=layout.offset("data"))
        code += value + memory_op("i64.load", offset=layout.offset("len")) + OP["i32.wrap_i64"]
        return (), code + call(backend.write_import)
    if ty.name == "bool":
        return (), value + OP["if"] + BLOCK_VOID + text("true") + OP["else"] + text("false") + OP["end"]
    if ty.name in {"f32", "f64"} and backend.float_writers:
        bits = OP["i32.reinterpret_f32" if ty.name == "f32" else "i64.reinterpret_f64"]
        return (), value + bits + call(backend.float_writers[int(ty.name[1:])])
    if ty.name in {"f32", "f64"}:
        if ty.name == "f32":
            value += OP["f64.promote_f32"]
        return (), value + const(int(ty.name[1:]), "i32") + call(backend.io_imports["number"])
    if ty.name in SCALARS:
        unsigned = ty.name.startswith("u")
        if SCALARS[ty.name] == "i32":
            value += OP["i64.extend_i32_u" if unsigned else "i64.extend_i32_s"]
        return (), value + const(int(unsigned), "i32") + call(backend.io_imports["integer"])
    if ty.name in {"array", "slice", "buffer"}:
        index = local_get(1)
        if ty.name == "array":
            data, length = value, const(ty.size, "i64")
        else:
            data = value + memory_op("i32.load", offset=layout.offset("data"))
            length = value + memory_op("i64.load", offset=layout.offset("len"))
        width = backend.layouts.layout(ty.elem, "wasm32").size
        address = data + index + OP["i32.wrap_i64"] + const(width, "i32") + OP["i32.mul"] + OP["i32.add"]
        code = text("[") + OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
        code += index + length + OP["i64.ge_u"] + OP["br_if"] + uleb(1)
        code += index + OP["i64.eqz"] + OP["i32.eqz"] + OP["if"] + BLOCK_VOID + text(", ") + OP["end"]
        code += at(address, ty.elem) + index + const(1, "i64") + OP["i64.add"] + local_set(1)
        return ("i64",), code + OP["br"] + uleb(0) + OP["end"] + OP["end"] + text("]")
    record = backend.ir.records[ty.name]
    name = shown_name(record)
    if record.kind == "enum":
        code = b""
        niche = niche_tag(record)
        for tag, variant in enumerate(record.children, 1):
            if niche:
                code += value + memory_op("i32.load") + const(-1, "i32") + OP["i32.ne" if tag == niche else "i32.eq"]
            else:
                code += value + memory_op("i32.load") + const(tag, "i32") + OP["i32.eq"]
            code += OP["if"] + BLOCK_VOID
            payload = variant.attrs["type"] != VOID
            code += text(f"{name}.{variant.value}" + "(" * payload)
            if payload:
                code += at(add_offset(value, layout.offset("payload", f"v_{tag}")), variant.attrs["type"]) + text(")")
            code += OP["end"]
        return (), code
    code = text(name + " {")
    for i, field in enumerate(record.children):
        code += text((", " if i else "") + field.value + ": ")
        code += at(add_offset(value, layout.offset("f_" + field.value)), field.attrs["type"])
    return (), code + text("}")


def set_error(backend, out, ty, message):
    code = failure_code(backend.ir.records, ty, message)
    return out + const(code, "i32") + memory_op("i32.store", offset=backend.layouts.layout(ty, "wasm32").offset("failed"))


def install_os_helpers(backend):
    """collect(out, name, count, token): size the host payload, allocate it exactly from the
    caller's allocator, then fill it."""
    wasi = bool(getattr(backend, "wasi", False) and backend.wasi_os_needed)
    kinds = backend.wasi_os_needed if wasi else backend.io_imports
    layout = backend.layouts.layout(Ty("buffer", Ty("u8")), "wasm32")
    alloc = backend.allocator
    backend.os_collect = {}
    out, name, count, token, total, data, attempt = range(7)
    results = dict.fromkeys((OS_QUERIES[name], node.attrs["resolved"]) for name, node, _ in backend.io_calls if name in OS_QUERIES)
    for kind, ty in sorted(results, key=lambda key: (key[0], str(key[1]))):
        payload = backend.layouts.layout(ty, "wasm32").offset("value")
        def fail(message):
            return set_error(backend, local_get(out), ty, message) + OP["return"]

        if wasi:
            from crank_lang.backends.direct_wasm.wasi_os import install_wasi_collect
            backend.os_collect[kind, ty] = install_wasi_collect(backend, kind, fail, payload, layout, OS_MESSAGES, CAP)
            continue
        prefix = local_get(name) + local_get(count) if kind == "env" else b""
        query = call(backend.io_imports[kind])
        # A host whose answer changes between the sizing and the filling call is
        # asked again: the block is released (an arena block too, so the arena
        # can still reset) and the payload re-sized, at most OS_QUERY_ATTEMPTS times.
        code = OP["loop"] + BLOCK_VOID
        code += prefix + const(0, "i32") + const(0, "i32") + query + local_tee(total)
        code += const(-1, "i32") + OP["i32.eq"] + OP["if"] + BLOCK_VOID + fail(OS_MESSAGES[0]) + OP["end"]
        code += local_get(total) + const(0, "i32") + OP["i32.lt_s"] + OP["if"] + BLOCK_VOID + fail(OS_MESSAGES[1]) + OP["end"]
        code += local_get(total) + OP["i32.eqz"] + OP["if"] + BLOCK_VOID + OP["return"] + OP["end"]
        code += local_get(total) + const(CAP, "i32") + OP["i32.gt_u"] + OP["if"] + BLOCK_VOID + fail(OS_MESSAGES[2]) + OP["end"]
        code += local_get(token) + local_get(total) + OP["i64.extend_i32_u"] + call(alloc.allocate_from) + local_tee(data)
        code += OP["i32.eqz"] + OP["if"] + BLOCK_VOID + fail(OS_MESSAGES[2]) + OP["end"]
        code += prefix + local_get(data) + local_get(total) + query + local_get(total) + OP["i32.ne"]
        code += OP["if"] + BLOCK_VOID + local_get(data) + call(alloc.release)
        code += local_get(attempt) + const(1, "i32") + OP["i32.add"] + local_tee(attempt)
        code += const(OS_QUERY_ATTEMPTS, "i32") + OP["i32.lt_u"] + OP["br_if"] + b"\x01"
        code += fail(OS_MESSAGES[1]) + OP["end"]
        code += OP["end"]
        code += local_get(out) + local_get(data) + memory_op("i32.store", offset=payload + layout.offset("data"))
        code += local_get(out) + local_get(total) + OP["i64.extend_i32_u"] + memory_op("i64.store", offset=payload + layout.offset("len"))
        code += local_get(out) + local_get(total) + OP["i64.extend_i32_u"] + memory_op("i64.store", offset=payload + layout.offset("capacity"))
        index = backend.module.declare_function(("i32", "i32", "i32", "i64"), None)
        backend.module.define_function(index, ("i32", "i32", "i32"), code)
        backend.os_collect[kind, ty] = index


def install_io_helpers(backend):
    if getattr(backend, "dir_list_scratch", None):
        from crank_lang.backends.direct_wasm.wasi_files import define_dir_list
        define_dir_list(backend)
    if "args" in backend.io_imports or "env" in backend.io_imports or getattr(backend, "wasi_os_needed", None):
        install_os_helpers(backend)
    # read_key to the helper for the system allocator, and to the one for an arena.
    backend.read_all, backend.read_all_arena = {}, {}
    for name, node, args in backend.io_calls:
        if name not in {"read_stdin", "allocator_read_stdin", "allocator_read_file"}:
            continue
        key = read_key(name, node, args)
        if key not in backend.read_all:
            backend.read_all[key] = read_all_helper(backend, *key)
        if name != "read_stdin" and key not in backend.read_all_arena:
            backend.read_all_arena[key] = read_arena_helper(backend, *key)


def read_error(backend, out, ty, codes, message):
    """Store one of the two read failures in a zeroed result."""
    code = codes[("input read failed", "allocation failed").index(message)]
    return out + const(code, "i32") + memory_op("i32.store", offset=backend.layouts.layout(ty, "wasm32").offset("failed"))


def _read_chunk(source, read, data, used, capacity, count, failed):
    """Read into the unused tail and finish the enclosing block and loop."""
    code = source + local_get(data) + local_get(used) + OP["i32.add"]
    code += local_get(capacity) + local_get(used) + OP["i32.sub"] + read + local_tee(count)
    code += OP["i32.eqz"] + OP["br_if"] + uleb(1)
    # Room is bounded by CAP, below 2^31. One unsigned comparison catches
    # both a negative error and a host reporting more than it was offered.
    code += local_get(count) + local_get(capacity) + local_get(used) + OP["i32.sub"] + OP["i32.gt_u"]
    code += OP["if"] + BLOCK_VOID
    code += local_get(count) + const(0, "i32") + OP["i32.lt_s"] + OP["if"] + BLOCK_VOID + failed + OP["end"]
    code += OP["unreachable"] + OP["end"]
    code += local_get(used) + local_get(count) + OP["i32.add"] + local_set(used)
    code += OP["br"] + uleb(0) + OP["end"] + OP["end"]
    return code


def read_arena_helper(backend, with_handle, ty, codes):
    # read_arena(zeroed result pointer, EOF probe byte[, host file handle], arena token).
    # An arena is a fixed bump region and nothing else allocates during the
    # read: carve the whole free tail, read straight into it, then give back
    # everything past the bytes read. No copy and no abandoned block; a failed
    # read returns the block and zeroes what it wrote (SPEC.md, "Reading into
    # an allocator").
    buffer_ty = Ty("buffer", Ty("u8"))
    extra = int(with_handle)
    out, probe, token = 0, 1, 2 + extra
    data, used, capacity, count, slot, room = range(3 + extra, 9 + extra)
    source = local_get(2) if with_handle else b""
    alloc = backend.allocator
    read = call(backend.io_imports["file_read" if with_handle else "read"])
    used_field = lambda: local_get(slot) + memory_op("i64.load", 3, 16)

    undo = local_get(data) + OP["if"] + BLOCK_VOID
    undo += local_get(slot) + used_field() + local_get(capacity) + OP["i64.extend_i32_u"] + const(16, "i64") + OP["i64.add"]
    undo += OP["i64.sub"] + memory_op("i64.store", 3, 16)
    undo += local_get(slot) + local_get(slot) + memory_op("i32.load", 2, 24) + const(1, "i32") + OP["i32.sub"] + memory_op("i32.store", 2, 24)
    undo += global_get(alloc.live) + const(1, "i64") + OP["i64.sub"] + global_set(alloc.live)
    undo += local_get(data) + const(16, "i32") + OP["i32.sub"] + const(0, "i32")
    undo += local_get(used) + const(16, "i32") + OP["i32.add"] + memory_fill() + OP["end"]

    def fail(message):
        return undo + read_error(backend, local_get(out), ty, codes, message) + OP["return"]

    code = local_get(token) + call(alloc.arena_lookup) + local_set(slot)
    code += local_get(token) + call(alloc.arena_remaining) + const(-16, "i64") + OP["i64.and"] + local_tee(room)
    code += const(16, "i64") + OP["i64.ge_u"] + OP["if"] + BLOCK_VOID
    code += local_get(room) + const(16, "i64") + OP["i64.sub"] + local_set(room)
    code += local_get(room) + const(CAP, "i64") + OP["i64.gt_u"] + OP["if"] + BLOCK_VOID + const(CAP, "i64") + local_set(room) + OP["end"]
    code += local_get(token) + local_get(room) + call(alloc.arena_allocate) + local_set(data)
    code += local_get(room) + OP["i32.wrap_i64"] + local_set(capacity) + OP["end"]

    code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
    code += local_get(used) + local_get(capacity) + OP["i32.eq"] + OP["if"] + BLOCK_VOID
    code += source + local_get(probe) + const(1, "i32") + read + local_tee(count) + OP["i32.eqz"] + OP["br_if"] + uleb(2)
    code += local_get(count) + const(1, "i32") + OP["i32.gt_s"] + OP["if"] + BLOCK_VOID + OP["unreachable"] + OP["end"]
    code += local_get(count) + const(0, "i32") + OP["i32.lt_s"] + OP["if"] + BLOCK_VOID
    code += fail("input read failed") + OP["end"] + fail("allocation failed") + OP["end"]
    code += _read_chunk(source, read, data, used, capacity, count, fail("input read failed"))

    # No room for even an empty block: the input ended, the allocation fails.
    code += local_get(data) + OP["i32.eqz"] + OP["if"] + BLOCK_VOID + fail("allocation failed") + OP["end"]
    # Trim the block to the bytes read; count holds the rounded payload size.
    code += local_get(used) + const(15, "i32") + OP["i32.add"] + const(-16, "i32") + OP["i32.and"] + local_set(count)
    code += local_get(data) + const(12, "i32") + OP["i32.sub"] + local_get(count) + memory_op("i32.store", 2, 0)
    code += local_get(slot) + used_field() + local_get(capacity) + local_get(count) + OP["i32.sub"] + OP["i64.extend_i32_u"]
    code += OP["i64.sub"] + memory_op("i64.store", 3, 16)

    layout = backend.layouts.layout(buffer_ty, "wasm32")
    payload = backend.layouts.layout(ty, "wasm32").offset("value")
    code += local_get(out) + local_get(data) + memory_op("i32.store", offset=payload + layout.offset("data"))
    code += local_get(out) + local_get(used) + OP["i64.extend_i32_u"] + memory_op("i64.store", offset=payload + layout.offset("len"))
    code += local_get(out) + local_get(used) + OP["i64.extend_i32_u"] + memory_op("i64.store", offset=payload + layout.offset("capacity"))
    helper = backend.module.declare_function(("i32",) * (2 + extra) + ("i64",), None)
    backend.module.define_function(helper, ("i32",) * 5 + ("i64",), code)
    return helper


def read_all_helper(backend, with_handle, ty, codes):
    # read_all(zeroed result pointer, one scratch byte for the final EOF probe
    # [, host file handle passed first to every read]).
    buffer_ty = Ty("buffer", Ty("u8"))
    extra = int(with_handle)
    out, probe = 0, 1
    data, used, capacity, fresh, count = range(2 + extra, 7 + extra)
    source = local_get(2) if with_handle else b""
    alloc = backend.allocator
    read = call(backend.io_imports["file_read" if with_handle else "read"])
    release = local_get(data) + call(alloc.release)

    input_failed = release + read_error(backend, local_get(out), ty, codes, "input read failed") + OP["return"]

    # Allocate the first slab once. Growth then always has a nonempty
    # predecessor to copy and release, and always doubles its capacity.
    # All three allocation failure paths branch out of this outer block.
    code = OP["block"] + BLOCK_VOID
    code += const(4096, "i32") + local_tee(capacity) + OP["i64.extend_i32_u"]
    code += call(alloc.allocate) + local_tee(data) + OP["i32.eqz"] + OP["br_if"] + uleb(0)
    code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
    code += local_get(used) + local_get(capacity) + OP["i32.eq"] + OP["if"] + BLOCK_VOID
    code += local_get(capacity) + const(CAP, "i32") + OP["i32.eq"] + OP["if"] + BLOCK_VOID
    code += source + local_get(probe) + const(1, "i32") + read + local_tee(count) + OP["i32.eqz"] + OP["br_if"] + uleb(3)
    code += local_get(count) + const(1, "i32") + OP["i32.gt_s"] + OP["if"] + BLOCK_VOID + OP["unreachable"] + OP["end"]
    code += local_get(count) + const(0, "i32") + OP["i32.lt_s"] + OP["if"] + BLOCK_VOID
    code += input_failed + OP["end"] + OP["br"] + uleb(4) + OP["end"]

    code += local_get(capacity) + const(2, "i32") + OP["i32.mul"]
    code += local_tee(capacity) + OP["i64.extend_i32_u"] + call(alloc.allocate) + local_tee(fresh)
    code += OP["i32.eqz"] + OP["br_if"] + uleb(3)
    code += local_get(fresh) + local_get(data) + local_get(used) + memory_copy()
    code += release + local_get(fresh) + local_set(data) + OP["end"]

    code += _read_chunk(source, read, data, used, capacity, count, input_failed)

    layout = backend.layouts.layout(buffer_ty, "wasm32")
    payload = backend.layouts.layout(ty, "wasm32").offset("value")
    code += local_get(used) + OP["if"] + BLOCK_VOID
    code += local_get(out) + local_get(data) + memory_op("i32.store", offset=payload + layout.offset("data"))
    code += local_get(out) + local_get(used) + OP["i64.extend_i32_u"] + memory_op("i64.store", offset=payload + layout.offset("len"))
    code += local_get(out) + local_get(used) + OP["i64.extend_i32_u"] + memory_op("i64.store", offset=payload + layout.offset("capacity"))
    code += OP["else"] + release + OP["end"]
    code += OP["return"] + OP["end"]
    code += release + read_error(backend, local_get(out), ty, codes, "allocation failed")
    helper = backend.module.declare_function(("i32",) * (2 + extra), None)
    backend.module.define_function(helper, ("i32",) * 5, code)
    return helper


def allocator_token(emitter, target):
    from crank_lang.backends.direct_wasm.direct_wasm_memory import load
    return emitter.capture(emitter.place(target.children[0]) + load(Ty("u64")), Ty("u64"))


def emit_cancel(emitter, name, args):
    imports = emitter.backend.io_imports
    requested, ordinary, _ = CANCEL_IMPORTS[name]
    values, token = args[:-1], args[-1]
    if name == "host_stdin_read_cancel":
        code, destination = emit_into(emitter, values[0].children[0])
        operands = destination
    else:
        code, handle = emitter.capture(emitter.expr(values[0]), Ty("i32"))
        if name in {"host_file_read_cancel", "host_file_read_at_cancel"}:
            part, data = emit_into(emitter, values[1].children[0])
        else:
            part, data = emit_bytes(emitter, values[1])
        code += part
        operands = local_get(handle) + data
        if name == "host_file_read_at_cancel":
            operands += emitter.expr(values[2])
    if requested in imports:
        return code + operands + emitter.expr(token) + call(imports[requested])
    # Evaluate the token in source order even when the ordinary host cannot
    # interrupt a syscall. The bundled wrapper already checked the token.
    if ordinary is not None:
        return code + operands + emitter.expr(token) + OP["drop"] + call(imports[ordinary])
    return (code + emitter.expr(token) + OP["drop"] + local_get(handle) + const(2, "i32")
            + OP["i32.eq"] + OP["if"] + bytes([0x7f])
            + data + call(imports["write_error"]) + OP["else"]
            + data + call(imports["write_bytes"]) + OP["end"])


def emit_file(emitter, name, args):
    """One handle primitive: its env import, whose i32 status is the value."""
    request = call(emitter.backend.io_imports[FILE_IMPORTS[name]])
    if name == "host_net_take":
        return request
    if name in {"host_net_read", "host_net_write", "host_net_read_cancel", "host_net_write_cancel"}:
        # The host owns the single connection. Each call transfers at most
        # 64 KiB, even when the caller supplied a larger slice.
        view = args[0].children[0] if name.startswith("host_net_read") else args[0]
        code, data = emit_bytes(emitter, view, limit=65536)
        if name.endswith("_cancel"):
            data += emitter.expr(args[1])
        return code + data + request
    if name == "host_stdin_read":
        code, into = emit_into(emitter, args[0].children[0])
        return code + into + request
    if name == "host_path_open":
        code, path = emit_bytes(emitter, args[0])
        part, directory = emitter.capture(emitter.expr(args[1]), Ty("i32"))
        return code + part + path + local_get(directory) + request
    code, handle = emitter.capture(emitter.expr(args[0]), Ty("i32"))
    if name in {"host_net_close", "host_file_close", "host_file_sync", "host_file_size", "host_file_kind"}:
        return code + local_get(handle) + request
    if name in {"host_file_modified_ns", "host_file_read", "host_dir_list"}:
        part, into = emit_into(emitter, args[1].children[0])
        return code + part + local_get(handle) + into + request
    if name == "host_file_read_at":
        part, into = emit_into(emitter, args[1].children[0])
        where, at = emitter.capture(emitter.expr(args[2]), Ty("u64"))
        return code + part + where + local_get(handle) + into + local_get(at) + request
    if name == "host_file_truncate":
        where, size = emitter.capture(emitter.expr(args[1]), Ty("u64"))
        return code + where + local_get(handle) + local_get(size) + request
    part, data = emit_bytes(emitter, args[1])
    last = b""
    if name in {"host_dir_open", "host_dir_open_file"}:
        last = const(int(name == "host_dir_open"), "i32")
    elif name == "host_dir_rename":
        target, last = emit_bytes(emitter, args[2])
        part += target
    elif len(args) == 3:
        how, value = emitter.capture(emitter.expr(args[2]), Ty("i32"))
        part, last = part + how, local_get(value)
    return code + part + local_get(handle) + data + last + request


def emit_bytes(emitter, node, *, limit=None):
    """Evaluate a []u8 once and pass its pointer and bounded length as i32s."""
    ty = node.attrs["resolved"]
    code, value = emitter.capture(emitter.expr(node), ty)
    length = emitter.length(local_get(value), ty)
    if limit is not None:
        cap = const(limit, "i64")
        length += cap + length + cap + OP["i64.lt_u"] + OP["select"]
    return code, emitter.data(local_get(value), ty) + length + OP["i32.wrap_i64"]


def emit_into(emitter, place):
    return emit_bytes(emitter, place, limit=1 << 30)


def emit_read_all(emitter, name, node, args, result, ty):
    """The rest of stdin or of an open file into the caller's allocator."""
    backend, key = emitter.backend, read_key(name, node, args)
    code, token = allocator_token(emitter, args[0])
    source = b""
    if name == "allocator_read_file":
        part, handle = emitter.capture(emitter.expr(args[1]), Ty("i32"))
        code, source = code + part, local_get(handle)
    code += emitter.zero(result, ty) + local_get(token) + OP["i64.eqz"] + OP["if"] + BLOCK_VOID
    code += result + emitter.slot(Ty("u8")) + source + call(backend.read_all[key]) + OP["else"]
    code += result + emitter.slot(Ty("u8")) + source + local_get(token) + call(backend.read_all_arena[key])
    return code + OP["end"] + result


def emit_io(emitter, node, into=None):
    """into: where a read of READ_ALL_INTRINSICS builds its result, instead of a slot of this frame."""
    backend = emitter.backend
    name, args = backend.ir.call_parts(node)
    if name == "host_random_fill":
        code, destination = emit_into(emitter, args[0].children[0])
        return code + destination + call(backend.io_imports["random_fill"])
    if name == "__time_monotonic_ns":
        return call(backend.io_imports["monotonic_ns"])
    if name == "__time_wall_ns":
        return call(backend.io_imports["wall_ns"])
    if name == "__time_sleep_ns":
        code, nanos = emitter.capture(emitter.expr(args[0]), Ty("i64"))
        return code + local_get(nanos) + call(backend.io_imports["sleep_ns"])
    if name == "print":
        code, slots = emitter.eager_slots(args)
        for i, (arg, slot) in enumerate(zip(args, slots, strict=True)):
            if i:
                code += text_write(backend, " ", node)
            code += local_get(slot) + call(backend.printers[arg.attrs["resolved"]])
        return code + text_write(backend, "\n", node)

    if name in {"host_file_writeback", "host_file_sync_data"}:
        # No optional sync imports. Preserve evaluation of every argument.
        return b"".join(emitter.expr(arg) + OP["drop"] for arg in args) + const(-13, "i32")
    if name in CANCEL_IMPORTS:
        return emit_cancel(emitter, name, args)
    if name == "host_dir_lock":
        # No kernel lock grant in either Wasm ABI. Evaluate both operands as usual.
        return emitter.eager(args) + OP["drop"] * 2 + const(-15, "i32")
    if name == "host_net_listen":
        # No listener in a Wasm module: core/listener.crk reads this as ListenerUnavailable. Its operand is a plain number.
        return const(-5, "i32")
    if name in HOST_NETWORK_SERVE:
        # The same for core/server.crk, whose operands are plain values as well.
        return const(-5, "i64" if name == "host_net_serve" else "i32")
    if name in HOST_NETWORK_GRANT_INTRINSICS:
        if getattr(backend, "worker_network", False) != "slots" and getattr(backend, "wasi_socket", False) != "grants":
            return const(-1, "i32")
        request = call(backend.io_imports[name[5:]])
        if name in {"host_net_grant_read", "host_net_grant_write"}:
            view = args[1].children[0] if name.endswith("_read") else args[1]
            code, data = emit_bytes(emitter, view, limit=65536)
            return emitter.expr(args[0]) + code + data + request
        return emitter.eager(args) + request
    if name in HOST_FILE_INTRINSICS:
        return emit_file(emitter, name, args)
    ty = node.attrs["resolved"]
    result = emitter.slot(ty) if into is None else into
    if name == "read_stdin":
        return emitter.zero(result, ty) + result + emitter.slot(Ty("u8")) + call(backend.read_all[read_key(name, node, args)]) + result
    if name in {"allocator_read_stdin", "allocator_read_file"}:
        return emit_read_all(emitter, name, node, args, result, ty)
    if name in OS_QUERIES:
        collect = call(backend.os_collect[OS_QUERIES[name], ty])
        code, token = allocator_token(emitter, args[0])
        if name == "os.args":
            return code + emitter.zero(result, ty) + result + const(0, "i32") + const(0, "i32") + local_get(token) + collect + result
        source = args[1].attrs["resolved"]
        part, value = emitter.capture(emitter.expr(args[1]), source)
        code += part + emitter.zero(result, ty) + result + emitter.data(local_get(value), source)
        code += emitter.length(local_get(value), source) + OP["i32.wrap_i64"]
        return code + local_get(token) + collect + result

    source = args[0].attrs["resolved"]
    code, value = emitter.capture(emitter.expr(args[0]), source)
    code += emitter.zero(result, ty) + emitter.data(local_get(value), source)
    code += emitter.length(local_get(value), source) + OP["i32.wrap_i64"]
    code += call(backend.io_imports["write_bytes" if name == "write_stdout" else "write_error"])
    return code + OP["if"] + BLOCK_VOID + set_error(backend, result, ty, "output write failed") + OP["end"] + result
