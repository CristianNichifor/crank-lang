"""Direct Wasm entry points of export extern "C" fn (HOST-ABI.md, "C exports").

frontend/c_interop.wasm_export_wrapper states the same signatures in C for the
Clang backend: a slice is an address and an i32 count, a record crosses as an
address, and a record result goes through a leading one.
"""
from crank_lang.backends.direct_wasm.wasm_abi import STACK_BOTTOM, STACK_TOP, align, is_aggregate, value_type
from crank_lang.backends.direct_wasm.wasm_binary import (BLOCK_VOID, OP, call, const, global_set, local_get, local_tee,
                                                         memory_copy, memory_op)
from crank_lang.backends.direct_wasm.direct_wasm_memory import load, store
from crank_lang.frontend.c_interop import UNKNOWN_ERROR, null_record, null_slice, wasm_export_uses_memory
from crank_lang.frontend.export_surface import manifest
from crank_lang.frontend.frontend import Ty, VOID


def needs_memory(backend):
    """Whether some C export has an address in its Wasm signature."""
    return any(map(wasm_export_uses_memory, backend.surface.functions))


def message_addresses(backend):
    """(C name of an error enum, addresses of its messages by code, address for another number); interned before the static data ends."""
    for error in backend.surface.errors:
        enum = backend.ir.records[error.tag]
        yield error.c_name, *([backend.intern_string(text + "\0", enum)[0] for text in texts] for texts in (error.messages, [UNKNOWN_ERROR]))


def define_c_exports(backend):
    module = backend.module
    for name, addresses, (unknown,) in message_addresses(backend):
        code = b"".join(local_get(0) + const(number, "i32") + OP["i32.eq"] + OP["if"] + BLOCK_VOID
                        + const(address, "i32") + OP["return"] + OP["end"] for number, address in enumerate(addresses))
        module.define_function(module.declare_function(("i32",), "i32", export=f"{name}_message"), (), code + const(unknown, "i32"))
    if backend.component:
        backend.manifest.update(manifest(backend.surface))
        return define_component_exports(backend)
    for function in backend.surface.functions:
        index = backend.functions[function.name]
        parameters, result, code = entry_point(backend, function, index)
        if code == b"".join(map(local_get, range(len(parameters)))) + call(index):
            module.export_function(function.symbol, index)  # numbers and no stack to reset
        else: module.define_function(module.declare_function(parameters, result, export=function.symbol), (), code)
    backend.manifest.update(manifest(backend.surface))
    if backend.profile != "freestanding" and needs_memory(backend):
        module.define_function(module.declare_function(("i32",), "i32", export="crank_alloc"), (),
                               local_get(0) + OP["i64.extend_i32_u"] + call(backend.allocator.allocate))
        module.define_function(module.declare_function(("i32",), None, export="crank_free"), (),
                               local_get(0) + call(backend.allocator.release))


def entry_point(backend, function, index):
    """(parameter types, result type, code): check the addresses, reset the stack, build the descriptors, call."""
    parameters, checks, setup, arguments, slots = [], b"", b"", b"", []
    fn, result = backend.ir.functions[function.name], function.returns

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
    for param in function.params:
        ty = param.type
        if not is_aggregate(ty):
            pieces.append((None, None, local_get(add(value_type(ty)))))
            continue
        address = add("i32")
        layout, offset = slot(ty)
        if ty.name == "slice":
            count = add("i32")
            checks += trap_if(local_get(address) + OP["i32.eqz"] + local_get(count) + const(0, "i32") + OP["i32.ne"]
                              + OP["i32.and"], null_slice(param.name))
            pieces.append((offset, lambda at, address=address, count=count, layout=layout: (
                const(at + layout.offset("data"), "i32") + local_get(address) + memory_op("i32.store")
                + const(at + layout.offset("len"), "i32") + local_get(count) + OP["i64.extend_i32_u"] + memory_op("i64.store")), None))
        else:
            # A copy, as C passes it: the result may be written to the same place.
            checks += trap_if(local_get(address) + OP["i32.eqz"], null_record(param.name))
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


def define_component_exports(backend):
    """The entry points of a --component build: the canonical ABI instead of the HOST-ABI one, never both."""
    from crank_lang.backends.shared.wasm_component import REALLOC, component_exports, needs_realloc
    module, first = backend.module, next(iter(backend.ir.functions.values()))
    try: exports = component_exports(backend.ir)
    except ValueError as error: backend.fail(first, str(error))
    for export, name in zip(exports, backend.ir.exports.values(), strict=True):
        parameters, result, code = canonical_entry_point(backend, backend.ir.functions[name], backend.functions[name], export)
        module.define_function(module.declare_function(parameters, result, export=export.core_name), (), code)
    if not needs_realloc(exports): return
    if backend.profile == "freestanding": backend.fail(first, "a freestanding component has no allocator for a list")
    old, old_size, alignment, size, new = range(5)
    module.define_function(module.declare_function(("i32",) * 4, "i32", export=REALLOC), ("i32",), (
        # The host asks for the address of no bytes too; any aligned one will do, and nothing frees it.
        local_get(size) + OP["i32.eqz"] + OP["if"] + BLOCK_VOID + local_get(alignment) + OP["return"] + OP["end"]
        + local_get(size) + OP["i64.extend_i32_u"] + call(backend.allocator.allocate) + local_tee(new)
        + OP["i32.eqz"] + OP["if"] + BLOCK_VOID + OP["unreachable"] + OP["end"]
        + local_get(new) + local_get(alignment) + const(1, "i32") + OP["i32.sub"] + OP["i32.and"]
        + OP["if"] + BLOCK_VOID + OP["unreachable"] + OP["end"]
        + local_get(old_size) + OP["if"] + BLOCK_VOID
        + local_get(new) + local_get(old) + local_get(old_size) + local_get(size)
        + local_get(old_size) + local_get(size) + OP["i32.lt_u"] + OP["select"] + memory_copy()
        + local_get(old) + call(backend.allocator.release) + OP["end"]
        + local_get(new)))


def canonical_entry_point(backend, fn, index, export):
    """(parameter types, result type, code) of an export under the canonical ABI.

    A record arrives as its fields and is put together in the frame. A list is
    the caller's allocation from cabi_realloc, released after the call, which
    keeps it borrowed for the call. A result of more than one core value is
    written to the frame, whose address is the result; it holds until the next call.

    There are no R012 checks of addresses as in entry_point: the host of a
    component never chooses one. The address of a list is what cabi_realloc
    returned, which traps instead of returning null, and the host itself traps
    on one that is misaligned or out of bounds (CanonicalABI.md,
    store_list_into_range). A record arrives as values and a result leaves
    through storage of the guest.
    """
    from crank_lang.backends.shared.wasm_component import core_signature, discriminant_size, payload_offset, result_in_memory, size
    parameters, setup, arguments, slots, lists, pieces = [], b"", b"", [], [], []
    result, records = fn.attrs["return"], backend.ir.records

    def add(wasm_type):
        parameters.append(wasm_type)
        return len(parameters) - 1

    def reserve(size):
        slots.append((align(sum(size for _, size in slots)), align(size)))
        return slots[-1][0]

    def leaves(ty, at=0):
        """(offset, type) of each number of a record."""
        layout = backend.layouts.layout(ty, "wasm32")
        for field in records[ty.name].children:
            if is_aggregate(field.attrs["type"]): yield from leaves(field.attrs["type"], at + layout.offset("f_" + field.value))
            else: yield at + layout.offset("f_" + field.value), field.attrs["type"]

    out = None
    if result.name == "error" or is_aggregate(result):
        out = reserve(backend.layouts.layout(result, "wasm32").size)
        pieces.append((out, lambda at: b"", None))
    area = reserve(size(export.result)) if result.name == "error" else out
    for param in fn.attrs["params"]:
        ty = param.attrs["type"]
        if not is_aggregate(ty):
            pieces.append((None, None, local_get(add(value_type(ty)))))
            continue
        layout = backend.layouts.layout(ty, "wasm32")
        offset = reserve(layout.size)
        if ty.name == "slice":
            address, count = add("i32"), add("i32")
            lists.append((address, count))
            pieces.append((offset, lambda at, address=address, count=count, layout=layout: (
                const(at + layout.offset("data"), "i32") + local_get(address) + memory_op("i32.store")
                + const(at + layout.offset("len"), "i32") + local_get(count) + OP["i64.extend_i32_u"] + memory_op("i64.store")), None))
        else:
            fields = [(at, field, add(value_type(field))) for at, field in leaves(ty)]
            pieces.append((offset, lambda at, fields=fields: b"".join(
                const(at + offset, "i32") + local_get(local) + store(field) for offset, field, local in fields), None))
    if tuple(parameters) != core_signature(export)[0]: backend.fail(fn, "the canonical ABI has other parameters than this entry point")
    base = STACK_TOP - align(sum(size for _, size in slots))
    if base < STACK_BOTTOM: backend.fail(fn, "the records of a C export exceed the bounded stack")
    for offset, fill, argument in pieces:
        if fill is not None:
            setup += fill(base + offset)
            argument = const(base + offset, "i32")
        arguments += argument
    if backend.memory: setup = const(base, "i32") + global_set(backend.stack_global) + setup
    code = setup + arguments + call(index)
    release = b"".join(local_get(count) + OP["if"] + BLOCK_VOID + local_get(address) + call(backend.allocator.release) + OP["end"]
                       for address, count in lists)
    if result.name == "error":
        error = backend.layouts.layout(result, "wasm32")
        failed = const(base + out, "i32") + load(Ty("i32"), error.offset("failed"))
        payload = const(base + area + payload_offset(export.result), "i32")
        store_case = memory_op({1: "i32.store8", 2: "i32.store16", 4: "i32.store"}[discriminant_size(len(export.result.error.labels))])
        value = b"" if result.elem == VOID else (
            payload + const(base + out + error.offset("value"), "i32")
            + const(backend.layouts.layout(result.elem, "wasm32").size, "i32") + memory_copy())
        # The case of a result is 0 for the value and 1 for the error, whose own case is the code minus 1.
        code += (const(base + area, "i32") + failed + const(0, "i32") + OP["i32.ne"] + memory_op("i32.store8")
                 + failed + OP["if"] + BLOCK_VOID + payload + failed + const(1, "i32") + OP["i32.sub"] + store_case
                 + OP["else"] + value + OP["end"] + release + const(base + area, "i32"))
        return tuple(parameters), "i32", code
    if not is_aggregate(result): return tuple(parameters), None if result == VOID else value_type(result), code + release
    if result_in_memory(export): return tuple(parameters), "i32", code + release + const(base + out, "i32")
    (offset, field), = leaves(result)
    return tuple(parameters), value_type(field), code + release + const(base + out, "i32") + load(field, offset)
