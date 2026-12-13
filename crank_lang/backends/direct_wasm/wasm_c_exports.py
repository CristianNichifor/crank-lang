"""Direct Wasm entry points of export extern "C" fn (HOST-ABI.md, "C exports").

frontend/c_interop.wasm_export_wrapper states the same signatures in C for the
Clang backend: a slice is an address and an i32 count, a record crosses as an
address, and a record result goes through a leading one.
"""
from crank_lang.backends.direct_wasm.wasm_abi import STACK_BOTTOM, STACK_TOP, align, is_aggregate, value_type
from crank_lang.backends.direct_wasm.wasm_binary import (BLOCK_VOID, OP, call, const, global_set, local_get, memory_copy,
                                                         memory_op)
from crank_lang.backends.direct_wasm.direct_wasm_memory import load, store
from crank_lang.frontend.c_interop import (add_c_exports, c_error_enums, c_error_messages, null_record, null_slice,
                                           wasm_export_uses_memory)
from crank_lang.frontend.frontend import Ty, VOID


def needs_memory(ir):
    """Whether some C export has an address in its Wasm signature."""
    return any(wasm_export_uses_memory(ir.functions[name]) for name in ir.exports.values())


def error_texts(backend):
    """(enum name, addresses by code, address for another number); interned before the static data ends."""
    functions = [backend.ir.functions[name] for name in backend.ir.exports.values()]
    for name, enum in c_error_enums(functions, backend.ir.records, backend.ir.c_library).items():
        messages, unknown = c_error_messages(enum)
        yield name, *([backend.intern_string(text + "\0", enum)[0] for text in texts] for texts in (messages, [unknown]))


def define_c_exports(backend):
    module = backend.module
    for name, addresses, (unknown,) in error_texts(backend):
        code = b"".join(local_get(0) + const(number, "i32") + OP["i32.eq"] + OP["if"] + BLOCK_VOID
                        + const(address, "i32") + OP["return"] + OP["end"] for number, address in enumerate(addresses))
        module.define_function(module.declare_function(("i32",), "i32", export=f"{name}_message"), (), code + const(unknown, "i32"))
    for name in backend.ir.exports.values():
        fn = backend.ir.functions[name]
        parameters, result, code = entry_point(backend, fn, backend.functions[name])
        if code == b"".join(map(local_get, range(len(parameters)))) + call(backend.functions[name]):
            module.export_function(fn.attrs["c_export"], backend.functions[name])  # numbers and no stack to reset
        else: module.define_function(module.declare_function(parameters, result, export=fn.attrs["c_export"]), (), code)
    add_c_exports(backend.manifest, backend.ir)
    if backend.profile != "freestanding" and needs_memory(backend.ir):
        module.define_function(module.declare_function(("i32",), "i32", export="crank_alloc"), (),
                               local_get(0) + OP["i64.extend_i32_u"] + call(backend.allocator.allocate))
        module.define_function(module.declare_function(("i32",), None, export="crank_free"), (),
                               local_get(0) + call(backend.allocator.release))


def entry_point(backend, fn, index):
    """(parameter types, result type, code): check the addresses, reset the stack, build the descriptors, call."""
    parameters, checks, setup, arguments, slots = [], b"", b"", b"", []
    result = fn.attrs["return"]

    def add(wasm_type):
        parameters.append(wasm_type)
        return len(parameters) - 1

    def trap_if(condition, message):
        if backend.no_trap: return b""
        return condition + OP["if"] + BLOCK_VOID + backend.trap(fn, "R012", message) + OP["end"]

    def slot(ty):
        """The offset of a new frame slot; the frame's address is known when all of them are."""
        layout = backend.layouts.layout(ty, "wasm32")
        slots.append((align(sum(size for _, size in slots)), align(layout.size)))
        return layout, slots[-1][0]

    if result.name != "error" and is_aggregate(result):
        address = add("i32")
        checks += trap_if(local_get(address) + OP["i32.eqz"], null_record("the result"))
        arguments += local_get(address)
    pieces = []
    if result.name == "error":
        error, offset = slot(result)
        pieces.append((offset, lambda at: b"", None))
    for param in fn.attrs["params"]:
        ty = param.attrs["type"]
        if not is_aggregate(ty):
            pieces.append((None, None, local_get(add(value_type(ty)))))
            continue
        address = add("i32")
        layout, offset = slot(ty)
        if ty.name == "slice":
            count = add("i32")
            checks += trap_if(local_get(address) + OP["i32.eqz"] + local_get(count) + const(0, "i32") + OP["i32.ne"]
                              + OP["i32.and"], null_slice(param))
            pieces.append((offset, lambda at, address=address, count=count, layout=layout: (
                const(at + layout.offset("data"), "i32") + local_get(address) + memory_op("i32.store")
                + const(at + layout.offset("len"), "i32") + local_get(count) + OP["i64.extend_i32_u"] + memory_op("i64.store")), None))
        else:
            # A copy, as C passes it: the result may be written to the same place.
            checks += trap_if(local_get(address) + OP["i32.eqz"], null_record(param.value))
            pieces.append((offset, lambda at, address=address, size=layout.size: (
                const(at, "i32") + local_get(address) + const(size, "i32") + memory_copy()), None))
    out = None
    if result.name == "error" and result.elem != VOID:
        out = add("i32")
        checks += trap_if(local_get(out) + OP["i32.eqz"], null_record("the result"))
    base = STACK_TOP - align(sum(size for _, size in slots))
    if base < STACK_BOTTOM: backend.fail(fn, "the records of a C export exceed the bounded stack")
    for offset, fill, argument in pieces:
        if fill is not None:
            setup += fill(base + offset)
            argument = const(base + offset, "i32")
        arguments += argument
    if backend.memory: setup = const(base, "i32") + global_set(backend.stack_global) + setup
    code = checks + setup + arguments + call(index)
    if result.name == "error":
        # Its slot is the first of the frame. An error leaves the caller's value alone.
        failed = const(base, "i32") + load(Ty("i32"), error.offset("failed"))
        code += failed + OP["if"] + BLOCK_VOID + failed + OP["return"] + OP["end"]
        if out is not None:
            value = error.offset("value")
            code += local_get(out) + (
                const(base + value, "i32") + const(backend.layouts.layout(result.elem, "wasm32").size, "i32") + memory_copy()
                if is_aggregate(result.elem) else const(base, "i32") + load(result.elem, value) + store(result.elem))
        return tuple(parameters), "i32", code + const(0, "i32")
    return tuple(parameters), None if is_aggregate(result) or result == VOID else value_type(result), code
