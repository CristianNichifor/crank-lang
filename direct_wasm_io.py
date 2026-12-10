"""Private direct-Wasm helpers for synchronous host IO."""
from frontend import Ty, VOID
from wasm_abi import SCALARS
from backend_layouts import niche_tag
from wasm_allocator import CAP
from wasm_binary import (BLOCK_VOID, OP, VALTYPE, call, const, local_get, local_set,
                         local_tee, memory_copy, memory_op, uleb)


IMPORTS = {
    "write": (("i32", "i32"), None),
    "number": (("f64", "i32"), None),
    "integer": (("i64", "i32"), None),
    "read": (("i32", "i32"), "i32"),
    "write_bytes": (("i32", "i32"), "i32"),
    "args": (("i32", "i32"), "i32"),
    "env": (("i32", "i32", "i32", "i32"), "i32"),
}
OS_QUERIES = {"os.args": "args", "os.env": "env"}
OS_MESSAGES = ("environment variable not set", "host query failed", "allocation failed")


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
        elif name == "read_stdin":
            needed.add("read")
            backend.intern_string("input read failed", node)
            backend.intern_string("allocation failed", node)
        elif name == "write_stdout":
            needed.add("write_bytes")
            backend.intern_string("output write failed", node)
        elif name in OS_QUERIES:
            needed.add(OS_QUERIES[name])
            for message in OS_MESSAGES:
                backend.intern_string(message, node)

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

    # Build printers while their punctuation can still enter the static pool.
    backend.printers = {
        ty: backend.module.declare_function((SCALARS.get(ty.name, "i32"),), None)
        for ty in printed
    }
    for ty, node in printed.items():
        locals_, code = printer(backend, ty, node)
        backend.module.define_function(backend.printers[ty], locals_, code)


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
    """collect(out, name, count): size the host payload, allocate it exactly, then fill it."""
    if getattr(backend, "wasi", False) and backend.wasi_os_needed:
        from wasi_os import install_wasi_os
        backend.io_imports.update(install_wasi_os(backend, backend.wasi_os_needed))
    ty = Ty("error", Ty("buffer", Ty("u8")))
    layout = backend.layouts.layout(Ty("buffer", Ty("u8")), "wasm32")
    payload = backend.layouts.layout(ty, "wasm32").offset("value")
    alloc = backend.allocator
    backend.os_collect = {}
    for kind in ("args", "env"):
        if kind not in backend.io_imports:
            continue
        out, name, count, total, data = range(5)
        prefix = local_get(name) + local_get(count) if kind == "env" else b""
        query = call(backend.io_imports[kind])

        def fail(message):
            return set_error(backend, local_get(out), ty, message) + OP["return"]

        code = prefix + const(0, "i32") + const(0, "i32") + query + local_tee(total)
        code += const(-1, "i32") + OP["i32.eq"] + OP["if"] + BLOCK_VOID + fail(OS_MESSAGES[0]) + OP["end"]
        code += local_get(total) + const(0, "i32") + OP["i32.lt_s"] + OP["if"] + BLOCK_VOID + fail(OS_MESSAGES[1]) + OP["end"]
        code += local_get(total) + OP["i32.eqz"] + OP["if"] + BLOCK_VOID + OP["return"] + OP["end"]
        code += local_get(total) + const(CAP, "i32") + OP["i32.gt_u"] + OP["if"] + BLOCK_VOID + fail(OS_MESSAGES[2]) + OP["end"]
        code += local_get(total) + OP["i64.extend_i32_u"] + call(alloc.allocate) + local_tee(data)
        code += OP["i32.eqz"] + OP["if"] + BLOCK_VOID + fail(OS_MESSAGES[2]) + OP["end"]
        code += prefix + local_get(data) + local_get(total) + query + local_get(total) + OP["i32.ne"]
        code += OP["if"] + BLOCK_VOID + local_get(data) + call(alloc.release) + fail(OS_MESSAGES[1]) + OP["end"]
        code += local_get(out) + local_get(data) + memory_op("i32.store", offset=payload + layout.offset("data"))
        code += local_get(out) + local_get(total) + OP["i64.extend_i32_u"] + memory_op("i64.store", offset=payload + layout.offset("len"))
        code += local_get(out) + local_get(total) + OP["i64.extend_i32_u"] + memory_op("i64.store", offset=payload + layout.offset("capacity"))
        index = backend.module.declare_function(("i32", "i32", "i32"), None)
        backend.module.define_function(index, ("i32", "i32"), code)
        backend.os_collect[kind] = index


def install_io_helpers(backend):
    if "args" in backend.io_imports or "env" in backend.io_imports or getattr(backend, "wasi_os_needed", None):
        install_os_helpers(backend)
    if "read" not in backend.io_imports:
        return
    # read_all(zeroed result pointer, one scratch byte for the final EOF probe).
    buffer_ty = Ty("buffer", Ty("u8"))
    ty = Ty("error", buffer_ty)
    out, probe, data, used, capacity, fresh, count = range(7)
    alloc = backend.allocator
    read = call(backend.io_imports["read"])
    release = local_get(data) + call(alloc.release)

    def fail(message):
        return release + set_error(backend, local_get(out), ty, message) + OP["return"]

    code = OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
    code += local_get(used) + local_get(capacity) + OP["i32.eq"] + OP["if"] + BLOCK_VOID
    code += local_get(capacity) + const(CAP, "i32") + OP["i32.eq"] + OP["if"] + BLOCK_VOID
    code += local_get(probe) + const(1, "i32") + read + local_tee(count) + OP["i32.eqz"] + OP["br_if"] + uleb(3)
    code += local_get(count) + const(1, "i32") + OP["i32.gt_s"] + OP["if"] + BLOCK_VOID + OP["unreachable"] + OP["end"]
    code += local_get(count) + const(0, "i32") + OP["i32.lt_s"] + OP["if"] + BLOCK_VOID
    code += fail("input read failed") + OP["end"] + fail("allocation failed") + OP["end"]

    code += local_get(capacity) + OP["if"] + VALTYPE["i32"]
    code += local_get(capacity) + const(2, "i32") + OP["i32.mul"] + OP["else"] + const(4096, "i32") + OP["end"]
    code += local_tee(capacity) + OP["i64.extend_i32_u"] + call(alloc.allocate) + local_tee(fresh)
    code += OP["i32.eqz"] + OP["if"] + BLOCK_VOID + fail("allocation failed") + OP["end"]
    code += local_get(fresh) + local_get(data) + local_get(used) + memory_copy()
    code += release + local_get(fresh) + local_set(data) + OP["end"]

    code += local_get(data) + local_get(used) + OP["i32.add"]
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
    backend.read_all = backend.module.declare_function(("i32", "i32"), None)
    backend.module.define_function(backend.read_all, ("i32",) * 5, code)


def emit_io(emitter, node):
    backend = emitter.backend
    name, args = backend.ir.call_parts(node)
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
    if name in OS_QUERIES:
        collect = call(backend.os_collect[OS_QUERIES[name]])
        if name == "os.args":
            return emitter.zero(result, ty) + result + const(0, "i32") + const(0, "i32") + collect + result
        source = args[0].attrs["resolved"]
        code, value = emitter.capture(emitter.expr(args[0]), source)
        code += emitter.zero(result, ty) + result + emitter.data(local_get(value), source)
        code += emitter.length(local_get(value), source) + OP["i32.wrap_i64"]
        return code + collect + result

    source = args[0].attrs["resolved"]
    code, value = emitter.capture(emitter.expr(args[0]), source)
    code += emitter.zero(result, ty) + emitter.data(local_get(value), source)
    code += emitter.length(local_get(value), source) + OP["i32.wrap_i64"] + call(backend.io_imports["write_bytes"])
    return code + OP["if"] + BLOCK_VOID + set_error(backend, result, ty, "output write failed") + OP["end"] + result
