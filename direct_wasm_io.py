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
}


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

    floats = sorted(int(ty.name[1:]) for ty in printed if ty.name in {"f32", "f64"})
    # A build that can recompile (uni.py build) prints floats with the compiled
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
        from wasi_target import install_wasi_io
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


def install_io_helpers(backend):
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

    source = args[0].attrs["resolved"]
    code, value = emitter.capture(emitter.expr(args[0]), source)
    code += emitter.zero(result, ty) + emitter.data(local_get(value), source)
    code += emitter.length(local_get(value), source) + OP["i32.wrap_i64"] + call(backend.io_imports["write_bytes"])
    return code + OP["if"] + BLOCK_VOID + set_error(backend, result, ty, "output write failed") + OP["end"] + result
