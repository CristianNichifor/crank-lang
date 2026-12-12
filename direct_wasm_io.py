"""Private direct-Wasm helpers for synchronous host IO."""
from frontend import HOST_FILE_INTRINSICS, Ty, VOID
from wasm_abi import SCALARS
from backend_layouts import niche_tag
from wasm_allocator import CAP
from wasm_binary import (BLOCK_VOID, OP, VALTYPE, call, const, local_get, local_set,
                         local_tee, memory_copy, memory_fill, memory_op, uleb, global_get, global_set)


IMPORTS = {
    "write": (("i32", "i32"), None),
    "number": (("f64", "i32"), None),
    "integer": (("i64", "i32"), None),
    "read": (("i32", "i32"), "i32"),
    "write_bytes": (("i32", "i32"), "i32"),
    "monotonic_ns": ((), "i64"),
    "write_error": (("i32", "i32"), "i32"),
    "file_open": (("i32", "i32", "i32"), "i32"),
    "file_read": (("i32", "i32", "i32"), "i32"),
    "file_write": (("i32", "i32", "i32"), "i32"),
    "file_close": (("i32",), "i32"),
    "dir_open": (("i32", "i32", "i32", "i32"), "i32"),
    "dir_list": (("i32", "i32", "i32"), "i32"),
    "args": (("i32", "i32"), "i32"),
    "env": (("i32", "i32", "i32", "i32"), "i32"),
}
OS_QUERIES = {"os.args": "args", "os.env": "env"}
# core.fs handle primitives: the env import each needs and the errors it can report.
FILE_IMPORTS = {
    "host_file_open": ("file_open", ("files are not available", "file open failed")),
    "host_file_read": ("file_read", ("input read failed",)),
    "host_file_write": ("file_write", ("file write failed",)),
    "host_file_close": ("file_close", ("file close failed",)),
    "allocator_read_file": ("file_read", ("input read failed", "allocation failed")),
    "host_stdin_read": ("read", ("input read failed",)),
    "host_dir_open": ("dir_open", ("directories are not available", "path crosses a symbolic link", "directory open failed")),
    "host_dir_open_file": ("dir_open", ("directories are not available", "path crosses a symbolic link", "file open failed")),
    "host_dir_list": ("dir_list", ("directory read failed",)),
}
OS_MESSAGES = ("environment variable not set", "host query failed", "allocation failed")
OS_QUERY_ATTEMPTS = 3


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
            backend.intern_string("input read failed", node)
            backend.intern_string("allocation failed", node)
        elif name == "__time_monotonic_ns":
            needed.add("monotonic_ns")
        elif name in FILE_IMPORTS:
            import_name, texts = FILE_IMPORTS[name]
            needed.add(import_name)
            for text in texts:
                backend.intern_string(text, node)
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
            from direct_wasm import FloatFormatterRequired
            raise FloatFormatterRequired()
        # Floats print through the compiled core/format_float, not a host import.
        needed.discard("number")

    if getattr(backend, "wasi", False):
        from wasi_os import import_wasi_os
        from wasi_target import install_wasi_io
        backend.wasi_os_needed = needed & {"args", "env"}
        import_wasi_os(backend, backend.wasi_os_needed)
        backend.io_imports = install_wasi_io(backend, needed, main or backend.io_calls[0][1])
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
    from direct_wasm_memory import add_offset, load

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
    name = record.attrs.get("display_name", ty.name)
    if record.kind == "enum":
        code = b""
        niche = niche_tag(record)
        for tag, variant in enumerate(record.children, 1):
            if niche:
                code += value + memory_op("i32.load") + const(-1, "i32") + OP["i32.ne" if tag == niche else "i32.eq"]
            else:
                code += value + memory_op("i32.load") + const(tag, "i32") + OP["i32.eq"]
            code += OP["if"] + BLOCK_VOID
            code += text(f"{name}.{variant.value}(")
            if variant.attrs["type"] != VOID:
                code += at(add_offset(value, layout.offset("payload", f"v_{tag}")), variant.attrs["type"])
            code += text(")") + OP["end"]
        return (), code
    code = text(name + " {")
    for i, field in enumerate(record.children):
        code += text((", " if i else "") + field.value + ": ")
        code += at(add_offset(value, layout.offset("f_" + field.value)), field.attrs["type"])
    return (), code + text("}")


def set_error(backend, out, ty, message):
    layout = backend.layouts.layout(ty, "wasm32")
    string = backend.layouts.layout(Ty("str"), "wasm32")
    data = message.encode("utf-8")
    offset = layout.offset("error")
    code = out + const(1, "i32") + memory_op("i32.store", offset=layout.offset("failed"))
    code += out + const(backend.strings[data], "i32") + memory_op("i32.store", offset=offset + string.offset("data"))
    return code + out + const(len(data), "i64") + memory_op("i64.store", offset=offset + string.offset("len"))


def install_os_helpers(backend):
    """collect(out, name, count, token): size the host payload, allocate it exactly from the
    caller's allocator, then fill it."""
    wasi = bool(getattr(backend, "wasi", False) and backend.wasi_os_needed)
    kinds = backend.wasi_os_needed if wasi else backend.io_imports
    ty = Ty("error", Ty("buffer", Ty("u8")))
    layout = backend.layouts.layout(Ty("buffer", Ty("u8")), "wasm32")
    payload = backend.layouts.layout(ty, "wasm32").offset("value")
    alloc = backend.allocator
    backend.os_collect = {}
    out, name, count, token, total, data, attempt = range(7)
    for kind in ("args", "env"):
        if kind not in kinds:
            continue
        def fail(message):
            return set_error(backend, local_get(out), ty, message) + OP["return"]

        if wasi:
            from wasi_os import install_wasi_collect
            backend.os_collect[kind] = install_wasi_collect(backend, kind, fail, payload, layout, OS_MESSAGES, CAP)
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
        backend.os_collect[kind] = index


def install_io_helpers(backend):
    if "args" in backend.io_imports or "env" in backend.io_imports or getattr(backend, "wasi_os_needed", None):
        install_os_helpers(backend)
    if "read" in backend.io_imports:
        backend.read_all = read_all_helper(backend, backend.io_imports["read"], with_handle=False)
    names = {name for name, _, _ in backend.io_calls}
    if "allocator_read_file" in names:
        backend.read_all_file = read_all_helper(backend, backend.io_imports["file_read"], with_handle=True)
    if "allocator_read_stdin" in names:
        backend.read_all_arena = read_arena_helper(backend, backend.io_imports["read"], with_handle=False)
    if "allocator_read_file" in names:
        backend.read_all_file_arena = read_arena_helper(backend, backend.io_imports["file_read"], with_handle=True)


def read_arena_helper(backend, read_import, with_handle):
    # read_arena(zeroed result pointer, EOF probe byte[, host file handle], arena token).
    # An arena is a fixed bump region and nothing else allocates during the
    # read: carve the whole free tail, read straight into it, then give back
    # everything past the bytes read. No copy and no abandoned block; a failed
    # read returns the block and zeroes what it wrote (SPEC.md, "Reading into
    # an allocator").
    buffer_ty = Ty("buffer", Ty("u8"))
    ty = Ty("error", buffer_ty)
    extra = int(with_handle)
    out, probe, token = 0, 1, 2 + extra
    data, used, capacity, count, slot, room = range(3 + extra, 9 + extra)
    source = local_get(2) if with_handle else b""
    alloc = backend.allocator
    read = call(read_import)
    used_field = lambda: local_get(slot) + memory_op("i64.load", 3, 16)

    undo = local_get(data) + OP["if"] + BLOCK_VOID
    undo += local_get(slot) + used_field() + local_get(capacity) + OP["i64.extend_i32_u"] + const(16, "i64") + OP["i64.add"]
    undo += OP["i64.sub"] + memory_op("i64.store", 3, 16)
    undo += local_get(slot) + local_get(slot) + memory_op("i32.load", 2, 24) + const(1, "i32") + OP["i32.sub"] + memory_op("i32.store", 2, 24)
    undo += global_get(alloc.live) + const(1, "i64") + OP["i64.sub"] + global_set(alloc.live)
    undo += local_get(data) + const(16, "i32") + OP["i32.sub"] + const(0, "i32")
    undo += local_get(used) + const(16, "i32") + OP["i32.add"] + memory_fill() + OP["end"]

    def fail(message):
        return undo + set_error(backend, local_get(out), ty, message) + OP["return"]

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
    code += source + local_get(data) + local_get(used) + OP["i32.add"]
    code += local_get(capacity) + local_get(used) + OP["i32.sub"] + read + local_tee(count)
    code += const(0, "i32") + OP["i32.lt_s"] + OP["if"] + BLOCK_VOID + fail("input read failed") + OP["end"]
    code += local_get(count) + OP["i32.eqz"] + OP["br_if"] + uleb(1)
    code += local_get(count) + local_get(capacity) + local_get(used) + OP["i32.sub"] + OP["i32.gt_u"]
    code += OP["if"] + BLOCK_VOID + OP["unreachable"] + OP["end"]
    code += local_get(used) + local_get(count) + OP["i32.add"] + local_set(used)
    code += OP["br"] + uleb(0) + OP["end"] + OP["end"]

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


def read_all_helper(backend, read_import, with_handle):
    # read_all(zeroed result pointer, one scratch byte for the final EOF probe
    # [, host file handle passed first to every read]).
    buffer_ty = Ty("buffer", Ty("u8"))
    ty = Ty("error", buffer_ty)
    extra = int(with_handle)
    out, probe = 0, 1
    data, used, capacity, fresh, count = range(2 + extra, 7 + extra)
    source = local_get(2) if with_handle else b""
    alloc = backend.allocator
    read = call(read_import)
    release = local_get(data) + call(alloc.release)

    def fail(message):
        return release + set_error(backend, local_get(out), ty, message) + OP["return"]

    code = OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
    code += local_get(used) + local_get(capacity) + OP["i32.eq"] + OP["if"] + BLOCK_VOID
    code += local_get(capacity) + const(CAP, "i32") + OP["i32.eq"] + OP["if"] + BLOCK_VOID
    code += source + local_get(probe) + const(1, "i32") + read + local_tee(count) + OP["i32.eqz"] + OP["br_if"] + uleb(3)
    code += local_get(count) + const(1, "i32") + OP["i32.gt_s"] + OP["if"] + BLOCK_VOID + OP["unreachable"] + OP["end"]
    code += local_get(count) + const(0, "i32") + OP["i32.lt_s"] + OP["if"] + BLOCK_VOID
    code += fail("input read failed") + OP["end"] + fail("allocation failed") + OP["end"]

    code += local_get(capacity) + OP["if"] + VALTYPE["i32"]
    code += local_get(capacity) + const(2, "i32") + OP["i32.mul"] + OP["else"] + const(4096, "i32") + OP["end"]
    code += local_tee(capacity) + OP["i64.extend_i32_u"] + call(alloc.allocate) + local_tee(fresh)
    code += OP["i32.eqz"] + OP["if"] + BLOCK_VOID + fail("allocation failed") + OP["end"]
    code += local_get(fresh) + local_get(data) + local_get(used) + memory_copy()
    code += release + local_get(fresh) + local_set(data) + OP["end"]

    code += source + local_get(data) + local_get(used) + OP["i32.add"]
    code += local_get(capacity) + local_get(used) + OP["i32.sub"] + read + local_tee(count)
    code += const(0, "i32") + OP["i32.lt_s"] + OP["if"] + BLOCK_VOID + fail("input read failed") + OP["end"]
    code += local_get(count) + OP["i32.eqz"] + OP["br_if"] + uleb(1)
    code += local_get(count) + local_get(capacity) + local_get(used) + OP["i32.sub"] + OP["i32.gt_u"]
    code += OP["if"] + BLOCK_VOID + OP["unreachable"] + OP["end"]
    code += local_get(used) + local_get(count) + OP["i32.add"] + local_set(used)
    code += OP["br"] + uleb(0) + OP["end"] + OP["end"]

    layout = backend.layouts.layout(buffer_ty, "wasm32")
    payload = backend.layouts.layout(ty, "wasm32").offset("value")
    code += local_get(used) + OP["if"] + BLOCK_VOID
    code += local_get(out) + local_get(data) + memory_op("i32.store", offset=payload + layout.offset("data"))
    code += local_get(out) + local_get(used) + OP["i64.extend_i32_u"] + memory_op("i64.store", offset=payload + layout.offset("len"))
    code += local_get(out) + local_get(used) + OP["i64.extend_i32_u"] + memory_op("i64.store", offset=payload + layout.offset("capacity"))
    code += OP["else"] + release + OP["end"]
    helper = backend.module.declare_function(("i32",) * (2 + extra), None)
    backend.module.define_function(helper, ("i32",) * 5, code)
    return helper


def allocator_token(emitter, target):
    from direct_wasm_memory import load
    return emitter.capture(emitter.place(target.children[0]) + load(Ty("u64")), Ty("u64"))


def emit_file(emitter, name, args, result, ty):
    """core.fs handle primitives: one env file_* import each; the handle is the
    host's i32 and every negative status becomes the language error."""
    backend = emitter.backend
    imports = backend.io_imports
    payload = backend.layouts.layout(ty, "wasm32").offset("value") if ty.elem != VOID else None
    if name == "allocator_read_file":
        code, token = allocator_token(emitter, args[0])
        part, handle = emitter.capture(emitter.expr(args[1]), Ty("i32"))
        code += part + emitter.zero(result, ty) + local_get(token) + OP["i64.eqz"] + OP["if"] + BLOCK_VOID
        code += result + emitter.slot(Ty("u8")) + local_get(handle) + call(backend.read_all_file) + OP["else"]
        code += result + emitter.slot(Ty("u8")) + local_get(handle) + local_get(token) + call(backend.read_all_file_arena)
        return code + OP["end"] + result
    if name == "host_file_open":
        path_ty = args[0].attrs["resolved"]
        code, path = emitter.capture(emitter.expr(args[0]), path_ty)
        flag, write = emitter.capture(emitter.expr(args[1]), Ty("bool"))
        handle = emitter.local(Ty("i32"))
        code += flag + emitter.zero(result, ty)
        code += emitter.data(local_get(path), path_ty) + emitter.length(local_get(path), path_ty) + OP["i32.wrap_i64"]
        code += local_get(write) + call(imports["file_open"]) + local_tee(handle)
        code += const(0, "i32") + OP["i32.lt_s"] + OP["if"] + BLOCK_VOID
        # Status -2: the host supplies no file system (HOST-ABI.md).
        code += local_get(handle) + const(-2, "i32") + OP["i32.eq"] + OP["if"] + BLOCK_VOID
        code += set_error(backend, result, ty, "files are not available") + OP["else"]
        code += set_error(backend, result, ty, "file open failed") + OP["end"] + OP["else"]
        code += result + local_get(handle) + memory_op("i32.store", offset=payload) + OP["end"]
        return code + result
    if name == "host_stdin_read":
        return read_some(emitter, args[0].children[0], b"", imports["read"], result, ty, payload)
    code, handle = emitter.capture(emitter.expr(args[0]), Ty("i32"))
    if name == "host_file_close":
        code += emitter.zero(result, ty) + local_get(handle) + call(imports["file_close"])
        return code + OP["if"] + BLOCK_VOID + set_error(backend, result, ty, "file close failed") + OP["end"] + result
    if name in {"host_dir_open", "host_dir_open_file"}:
        path_ty = args[1].attrs["resolved"]
        part, path = emitter.capture(emitter.expr(args[1]), path_ty)
        opened = emitter.local(Ty("i32"))
        unavailable, link, failed = FILE_IMPORTS[name][1]
        code += part + emitter.zero(result, ty) + local_get(handle) + emitter.data(local_get(path), path_ty)
        code += emitter.length(local_get(path), path_ty) + OP["i32.wrap_i64"] + const(int(name == "host_dir_open"), "i32")
        code += call(imports["dir_open"]) + local_tee(opened) + const(0, "i32") + OP["i32.lt_s"] + OP["if"] + BLOCK_VOID
        # Status -2: no directory support; -3: a symbolic link (HOST-ABI.md).
        code += local_get(opened) + const(-2, "i32") + OP["i32.eq"] + OP["if"] + BLOCK_VOID
        code += set_error(backend, result, ty, unavailable) + OP["else"]
        code += local_get(opened) + const(-3, "i32") + OP["i32.eq"] + OP["if"] + BLOCK_VOID
        code += set_error(backend, result, ty, link) + OP["else"] + set_error(backend, result, ty, failed)
        code += OP["end"] + OP["end"] + OP["else"]
        code += result + local_get(opened) + memory_op("i32.store", offset=payload) + OP["end"]
        return code + result
    if name == "host_dir_list":
        return code + read_some(emitter, args[1].children[0], local_get(handle), imports["dir_list"], result, ty, payload,
                                "directory read failed")
    if name == "host_file_write":
        data_ty = args[1].attrs["resolved"]
        part, data = emitter.capture(emitter.expr(args[1]), data_ty)
        code += part + emitter.zero(result, ty) + local_get(handle) + emitter.data(local_get(data), data_ty)
        code += emitter.length(local_get(data), data_ty) + OP["i32.wrap_i64"] + call(imports["file_write"])
        return code + OP["if"] + BLOCK_VOID + set_error(backend, result, ty, "file write failed") + OP["end"] + result
    return code + read_some(emitter, args[1].children[0], local_get(handle), imports["file_read"], result, ty, payload)


def read_some(emitter, place, handle, read_import, result, ty, payload, message="input read failed"):
    """One host read of at most min(len, 2^30) bytes into the caller's view."""
    into_ty = place.attrs["resolved"]
    code, into = emitter.capture(emitter.expr(place), into_ty)
    count = emitter.local(Ty("i32"))
    code += emitter.zero(result, ty) + handle + emitter.data(local_get(into), into_ty)
    code += emitter.length(local_get(into), into_ty) + const(1 << 30, "i64") + emitter.length(local_get(into), into_ty)
    code += const(1 << 30, "i64") + OP["i64.lt_u"] + OP["select"] + OP["i32.wrap_i64"]
    code += call(read_import) + local_tee(count) + const(0, "i32") + OP["i32.lt_s"] + OP["if"] + BLOCK_VOID
    code += set_error(emitter.backend, result, ty, message) + OP["else"]
    code += result + local_get(count) + OP["i64.extend_i32_u"] + memory_op("i64.store", offset=payload) + OP["end"]
    return code + result

def emit_io(emitter, node):
    backend = emitter.backend
    name, args = backend.ir.call_parts(node)
    if name == "__time_monotonic_ns":
        return call(backend.io_imports["monotonic_ns"])
    if name == "print":
        code, slots = emitter.eager_slots(args)
        for i, (arg, slot) in enumerate(zip(args, slots, strict=True)):
            if i:
                code += text_write(backend, " ", node)
            code += local_get(slot) + call(backend.printers[arg.attrs["resolved"]])
        return code + text_write(backend, "\n", node)

    ty = node.attrs["resolved"]
    result = emitter.slot(ty)
    if name == "read_stdin":
        return emitter.zero(result, ty) + result + emitter.slot(Ty("u8")) + call(backend.read_all) + result
    if name == "allocator_read_stdin":
        code, token = allocator_token(emitter, args[0])
        code += emitter.zero(result, ty) + local_get(token) + OP["i64.eqz"] + OP["if"] + BLOCK_VOID
        code += result + emitter.slot(Ty("u8")) + call(backend.read_all) + OP["else"]
        code += result + emitter.slot(Ty("u8")) + local_get(token) + call(backend.read_all_arena) + OP["end"]
        return code + result
    if name in HOST_FILE_INTRINSICS or name == "allocator_read_file":
        return emit_file(emitter, name, args, result, ty)
    if name in OS_QUERIES:
        collect = call(backend.os_collect[OS_QUERIES[name]])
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
