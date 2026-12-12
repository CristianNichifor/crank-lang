"""Direct Wasm entry points of export extern "C" fn (HOST-ABI.md, "C exports").

frontend/c_interop.wasm_export_wrapper states the same signatures in C for the
Clang backend: a slice is an address and an i32 count, a record crosses as an
address, and a record result goes through a leading one.
"""
from crank_lang.backends.direct_wasm.wasm_abi import STACK_BOTTOM, STACK_TOP, align, is_aggregate, value_type
from crank_lang.backends.direct_wasm.wasm_binary import (BLOCK_VOID, OP, call, const, global_set, local_get, memory_copy,
                                                         memory_op)
from crank_lang.frontend.c_interop import add_c_exports, null_record, null_slice, wasm_export_uses_memory
from crank_lang.frontend.frontend import VOID


def needs_memory(ir):
    """Whether some C export has an address in its Wasm signature."""
    return any(wasm_export_uses_memory(ir.functions[name]) for name in ir.c_exports)


def define_c_exports(backend):
    module = backend.module
    for name in backend.ir.c_exports:
        fn = backend.ir.functions[name]
        parameters, result, code = entry_point(backend, fn, backend.functions[name])
        module.define_function(module.declare_function(parameters, result, export=fn.attrs["c_export"]), (), code)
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

    if is_aggregate(result):
        address = add("i32")
        checks += trap_if(local_get(address) + OP["i32.eqz"], null_record("the result"))
        arguments += local_get(address)
    pieces = []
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
    base = STACK_TOP - align(sum(size for _, size in slots))
    if base < STACK_BOTTOM: backend.fail(fn, "the records of a C export exceed the bounded stack")
    for offset, fill, argument in pieces:
        if fill is not None:
            setup += fill(base + offset)
            argument = const(base + offset, "i32")
        arguments += argument
    if backend.memory: setup = const(base, "i32") + global_set(backend.stack_global) + setup
    return tuple(parameters), None if is_aggregate(result) or result == VOID else value_type(result), checks + setup + arguments + call(index)
