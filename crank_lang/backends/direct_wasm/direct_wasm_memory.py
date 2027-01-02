"""Addressable value/error lowering using statically reserved shadow-stack frames.

Plain aggregates evaluate to snapshot addresses. Owning places keep their
storage identity until an explicit transfer. Frame slots are allocated at
compile time, including loop temporaries and scoped context values.
Frames descend within the single bounded memory; normal returns restore the old
pointer. Export wrappers in direct_wasm reset it after traps. Internal calls never
reset it. Host I/O can run with active guest frames. The supplied host adapter
guards against synchronous reentry into the same instance.
"""
from crank_lang.frontend.frontend import Ty, VOID, BOOL, INT_CHECKED_INTRINSICS, error_messages, is_id
from crank_lang.frontend.error_handlers import failure_code
from crank_lang.frontend.generic_data import vector_block_lanes
from crank_lang.frontend.range_loops import continues_loop
from crank_lang.semantics.liveness import expression_children
from crank_lang.ir import bounds_audit
from crank_lang.ir.bounds_facts import (bound_facts, guard_alias, retained_guard_aliases, sure_indexes, refuted_indexes, may_write,
                          may_write_index, view_index_proven, minimum_view_length, array_index_proven, exact_step,
                          stepped_facts, branch_facts, facts_after_statement,
                          call_result_facts, callee_result_bounds, call_index_proven, fact_survives, fact_written,
                          length_fact, sum_fact, copy_facts, floor_fact, guarded_step_facts, transitive_facts, descriptor_untouched, loop_invariant_facts)
from crank_lang.backends.c.native_freestanding import proven_no_trap_index
from crank_lang.backends.shared.function_index import FunctionIndex
from crank_lang.backends.shared.backend_sequence import plan_call, Parameter, StepKind
from crank_lang.integer_types import INTEGER_TYPES, UNSIGNED_INTEGERS
from crank_lang.ir.pass_verify import nodes
from crank_lang.backends.direct_wasm.wasm_abi import SCALARS, is_aggregate, value_type, signature, align, STACK_BOTTOM, ALIGNMENT
from crank_lang.backends.shared.copy_loops import BULK_ROUNDS, copy_loop, within
from crank_lang.backends.shared.resource_profile import STACK_TOP
from crank_lang.backends.shared.wasm_binary import (OP, BLOCK_VOID, VALTYPE, uleb, const, call, local_get,
                         local_set, local_tee, global_get, global_set, memory_op,
                         memory_copy, memory_fill)
from crank_lang.backends.direct_wasm.direct_wasm import FunctionEmitter, IO_INTRINSICS
from crank_lang.backends.direct_wasm import wasm_byte_count, wasm_error_data
from crank_lang.frontend.error_data import carries_data, result_carries_data
from crank_lang.backends.shared.backend_layouts import niche_tag
from crank_lang.semantics.place_addresses import address_taken_bindings, stable_view_bindings
from crank_lang.backends.shared.backend_cleanup import (CleanupScheduler, Deferred, ReleaseArena, ReleaseBuffer, OnSuccess,
                             ForEach, ForEachBuffer, DestroyField, OnVariant, ClearTag, CallDrop)
from crank_lang.backends.direct_wasm.wasm_allocator import CAP
from crank_lang.backends.direct_wasm.wasm_code import (FOLD_LIMIT, GLOBAL_GET, GLOBAL_SET, LOCAL_GET, LOCAL_TEE,
                                                       Unsupported, _instructions, _leb, _signed_leb)


# SIMD128 memargs: 16-byte alignment hint, zero offset. Array conversions
# use an alignment hint of one byte on the less-aligned scalar array side.
V128_LOAD = b"\xfd\x00\x04\x00"
V128_STORE = b"\xfd\x0b\x04\x00"
V128_LOAD_ARRAY = b"\xfd\x00\x00\x00"
V128_STORE_ARRAY = b"\xfd\x0b\x00\x00"


# Standard SIMD128 splat, extract_lane, replace_lane and ne opcodes.
# Only narrow integer extracts distinguish signed and unsigned lanes.
V128_INTEGER_LANES = {
    8:  (0x0f, 0x15, 0x17, 0x24),
    16: (0x10, 0x18, 0x1a, 0x2e),
    32: (0x11, 0x1b, 0x1c, 0x38),
    64: (0x12, 0x1d, 0x1e, 0xd7),
}
V128_FLOAT_LANES = {
    "f32": (0x13, 0x1f, 0x20, 0x42),
    "f64": (0x14, 0x21, 0x22, 0x48),
}


def v128_op(opcode):
    return b"\xfd" + uleb(opcode)


def v128_at(access, offset):
    """Replace the zero memory offset, retaining the original alignment hint."""
    return access if not offset else access[:-1] + uleb(offset)


def v128_result(result, values, store_op=V128_STORE):
    """Stack address/value pairs before storing, including across chunk boundaries.

    Evaluating the high half before writing either half preserves snapshots
    even if an output overlaps the source at a different offset.
    """
    code = b"".join(result + value for value in values)
    return code + b"".join(v128_at(store_op, 16 * i) for i in reversed(range(len(values))))


def v128_wrapping_add(bits, result, left, right, chunks=1):
    opcode = {8: 0x6e, 16: 0x8e, 32: 0xae, 64: 0xce}[bits]
    values = []
    for i in range(chunks):
        read = v128_at(V128_LOAD, i * 16)
        values.append(left + read + right + read + v128_op(opcode))
    return v128_result(result, values)


# SIMD128 arithmetic on the bundled specializations. pmin keeps the first
# operand on ties and unordered inputs, exactly the rule for select_less.
V128_FLOAT_OPS = {
    "abs": (0xe0, 0xec), "square_root": (0xe3, 0xef),
    "add": (0xe4, 0xf0), "sub": (0xe5, 0xf1), "mul": (0xe6, 0xf2),
    "div": (0xe7, 0xf3), "min": (0xe8, 0xf4), "max": (0xe9, 0xf5),
    "select_less": (0xea, 0xf6),
}


# Comparisons produce all-one lanes, and bitmask collects their sign bits.
V128_MASK_OPS = {
    # width: (eq, lt_s, lt_u, le_s, le_u, bitmask)
    8: (0x23, 0x25, 0x26, 0x29, 0x2a, 0x64),
    16: (0x2d, 0x2f, 0x30, 0x33, 0x34, 0x84),
    32: (0x37, 0x39, 0x3a, 0x3d, 0x3e, 0xa4),
    64: (0xd6, 0xd8, 0xd8, 0xda, 0xda, 0xc4),
    "f32": (0x41, 0x43, 0x43, 0x45, 0x45, 0xa4),
    "f64": (0x47, 0x49, 0x49, 0x4b, 0x4b, 0xc4),
}


def v128_constant(lanes, bits):
    return v128_op(0x0c) + b"".join(lane.to_bytes(bits // 8, "little") for lane in lanes)


def v128_shuffle(lanes, stride):
    return v128_op(0x0d) + bytes(lane * stride + byte for lane in lanes for byte in range(stride))


COMPACT_MASK_BINARY = {"bit_and": 0x4e, "bit_or": 0x50, "bit_xor": 0x51}
COMPACT_MASK_RESULTS = {"bitmask": Ty("u32"), "count": Ty("usize"), "any": BOOL, "all": BOOL}


def packed_compact_mask_body(name, types, result, shape):
    binary = COMPACT_MASK_BINARY.get(name)
    mask = types[0]
    if types != [mask] * (2 if binary is not None else 1):
        return None
    if result != COMPACT_MASK_RESULTS.get(name, mask):
        return None

    # Broadcast only the compact u32, even when it ends at a memory boundary.
    load_mask = v128_op(0x09) + b"\x02\x00"
    limit = v128_constant([(1 << shape.size) - 1] * 4, 32)
    value = local_get(1 if result == mask else 0) + load_mask
    if binary is not None:
        value += local_get(2) + load_mask + v128_op(binary)
    value += limit + v128_op(0x4e)
    if name in {"bit_not", "all"}:
        value += limit + v128_op(0x51)
    if name in {"any", "all"}:
        return value + v128_op(0x53) + (OP["i32.eqz"] if name == "all" else b"")

    value += v128_op(0x1b) + b"\x00"
    if result == mask:
        return local_get(0) + value + store(Ty("u32"))
    if name == "count":
        return value + OP["i32.popcnt"] + OP["i64.extend_i32_u"]
    return value


def packed_mask_body(name, types, result, shape, masks, lane):
    integer = INTEGER_TYPES.get(lane)
    bits = 128 // shape.size
    eq, lt_s, lt_u, le_s, le_u, bitmask = V128_MASK_OPS[bits if integer else lane]
    if name == "select" and len(types) == 3 and types[1] == types[2] == result and types[0] in masks:
        # Broadcast the compact bits, isolate one flag per lane, then turn
        # each nonzero flag into an all-one lane for v128.bitselect.
        flags = local_get(1) + load(Ty("u32"))
        if bits == 8:
            flags += v128_op(0x10)
            flags += local_get(1) + load(Ty("u32")) + v128_op(0x10)
            flags += v128_shuffle([0] * 8 + [1] * 8, 1)
        else:
            if bits == 64:
                flags += OP["i64.extend_i32_u"]
            flags += v128_op(V128_INTEGER_LANES[bits][0])
        mask = (flags + v128_constant((1 << (i % bits) for i in range(shape.size)), bits)
                + v128_op(0x4e) + v128_constant([0] * shape.size, bits)
                + v128_op(V128_INTEGER_LANES[bits][3]))
        return (local_get(0) + local_get(2) + V128_LOAD + local_get(3) + V128_LOAD
                + mask + v128_op(0x52) + V128_STORE)
    if name in {"equal", "less", "less_equal"} and len(types) == 2 and types[0] == types[1] and result in masks:
        unsigned = integer is not None and not integer.signed
        opcode = {"equal": eq, "less": lt_u if unsigned else lt_s,
                  "less_equal": le_u if unsigned else le_s}[name]
        # Bias unsigned i64 lanes into signed order. Wasm SIMD supplies
        # only signed i64x2 ordering comparisons.
        bias = (v128_constant([1 << 63] * 2, 64) + v128_op(0x51)
                if lane == "u64" and name != "equal" else b"")
        return (local_get(0) + local_get(1) + V128_LOAD + bias + local_get(2) + V128_LOAD
                + bias + v128_op(opcode) + v128_op(bitmask) + store(Ty("u32")))
    return None


def packed_float_reduction(name, shape, vector_local):
    lane = shape.elem.name
    count, stride = shape.size, 16 // shape.size
    extract = v128_op(V128_FLOAT_LANES[lane][1]) + b"\x00"
    vector = local_get(vector_local)
    code = local_get(0) + V128_LOAD + local_tee(vector_local)
    op = v128_op(V128_FLOAT_OPS[name.removeprefix("reduce_")][lane == "f64"])
    if name in {"reduce_add", "reduce_mul"}:
        # Adjacent pairs first, then combine the two results for f32x4.
        code += vector + vector + v128_shuffle([i ^ 1 for i in range(count)], stride) + op
        if count == 4:
            code += local_tee(vector_local) + vector + vector + v128_shuffle([2, 3, 0, 1], stride) + op
    else:
        # Keep the source's left fold and use lane zero as its accumulator.
        for i in range(1, count):
            code += vector + vector + v128_shuffle([i] * count, stride) + op
    return code + extract


def packed_slice_body(emitter, params, result):
    """Checked core:simd_slice access over the ordinary error-result ABI."""
    from crank_lang.backends.shared.simd_slice import transfer
    backend = emitter.backend
    if backend.trap_reports or backend.line_table or backend.dwarf_slots is not None:
        return None
    plan = transfer(emitter.fn, backend.ir)
    if plan is None:
        return None
    count, writing = plan
    if emitter.ires != writing or emitter.carries_data(result):
        return None
    error = backend.ir.records[result.size.name]
    vector = params[2].attrs["type"] if writing else result.elem
    element = params[0].attrs["type"].elem
    enabled = ((backend.experimental_v128 and element.name in INTEGER_TYPES)
               or (backend.experimental_float_v128 and element.name in V128_FLOAT_LANES))
    width = emitter.layout(vector).size
    stride = emitter.layout(element).size
    if not enabled or width not in (16, 32) or width != stride * count:
        return None
    if not writing:
        output = local_get(0)
        payload = emitter.layout(result).offset("value")
        clear = emitter.zero_except(output, result, [(payload, width)])
        if clear is None:
            return None

    # Arguments have already been evaluated in order. A load receives the
    # caller's aggregate output slot first. A store returns an i32 error code.
    first = 0 if writing else 1
    view = params[0].attrs["type"]
    fields = emitter.slice_fields.get(params[0].attrs["binding"])
    if fields is None:
        data = emitter.data(local_get(first), view)
        length = emitter.length(local_get(first), view)
    else:
        data, length = map(local_get, fields)
    offset = local_get(first + 1)
    # Compare in usize before scaling or narrowing. The first comparison
    # rejects offsets past the end even when Wasm's subtraction wraps.
    invalid = (offset + length + OP["i64.gt_u"] + length + offset + OP["i64.sub"]
               + const(count, "i64") + OP["i64.lt_u"] + OP["i32.or"])
    failure = const(failure_code(backend.ir.records, result, error.children[0].attrs["message"]), "i32")
    address = data + indexed_offset(offset, stride) + OP["i32.add"]
    setup, pointer = emitter.capture(address, Ty("u32"))
    backend.module.uses_simd128 = True
    if writing:
        # Stack every input chunk before changing the first destination byte.
        values = [local_get(2) + v128_at(V128_LOAD, i) for i in range(0, width, 16)]
        write = v128_result(local_get(pointer), values, V128_STORE_ARRAY)
        return (invalid + OP["if"] + VALTYPE["i32"] + failure + OP["else"]
                + setup + write + const(0, "i32") + OP["end"])

    values = [local_get(pointer) + v128_at(V128_LOAD_ARRAY, i) for i in range(0, width, 16)]
    copy = v128_result(add_offset(output, payload), values)
    return (invalid + OP["if"] + BLOCK_VOID + emitter.write_code(output, result, failure)
            + OP["else"] + setup + copy + clear + OP["end"])


def packed_simd_body(emitter):
    """Replace a trusted lane loop, retaining the ordinary aggregate ABI."""
    backend, fn = emitter.backend, emitter.fn
    identity = fn.attrs.get("specialization_identity")
    if not identity or not fn.attrs.get("core_module") or fn.attrs.get("using"):
        return None
    from crank_lang.frontend.frontend import core_module_path
    import re
    match = re.fullmatch(r"m[0-9]+__([a-z_]+)__ct_[0-9]+", fn.value)
    if not match:
        return None
    name = match[1]
    params, result = fn.attrs["params"], fn.attrs["return"]
    if name in {"load", "store"} and core_module_path(fn.token) == "simd_slice":
        return packed_slice_body(emitter, params, result)
    if not params or any(p.attrs["mutable"] or p.attrs.get("readonly") for p in params):
        return None
    types = [p.attrs["type"] for p in params]
    module = core_module_path(fn.token)
    vector = result if name == "select" else types[0]
    compact = module == "simd_mask" and (
        name in COMPACT_MASK_BINARY or name in COMPACT_MASK_RESULTS or name == "bit_not")
    if compact:
        mask_record = backend.ir.records.get(types[0].name)
        arguments = mask_record.attrs.get("type_arguments", ()) if mask_record else ()
        if (len(arguments) != 1 or core_module_path(mask_record.token) != "simd_mask"
                or [(field.value, field.attrs["type"]) for field in mask_record.children] != [("bits", Ty("u32"))]):
            return None
        vector = arguments[0]
    record = backend.ir.records.get(vector.name)
    shape = record.attrs.get("simd_shape") if record else None
    if not shape:
        return None
    lane = shape.elem.name
    integer = backend.experimental_v128 and lane in INTEGER_TYPES
    floating = backend.experimental_float_v128 and lane in V128_FLOAT_LANES
    if not (integer or floating):
        return None

    # Packed arithmetic, reductions and lane-mask shuffles below operate on
    # one register. Wider vectors use the bundled lane loops. Compact masks
    # still occupy exactly one u32, including all 32 byte-lane flags.
    if not compact and shape.size != vector_block_lanes(shape.elem):
        return None

    body = None
    if compact:
        body = packed_compact_mask_body(name, types, result, shape)
    elif module == "simd_mask":
        masks = {ty for ty in (result, types[0])
                 if (rec := backend.ir.records.get(ty.name)) is not None
                 and [(field.value, field.attrs["type"]) for field in rec.children] == [("bits", Ty("u32"))]}
        body = packed_mask_body(name, types, result, shape, masks, lane)
    elif (module == "simd_float" and floating and types == [vector] and result == shape.elem
          and name in {"reduce_add", "reduce_mul", "reduce_min", "reduce_max"}):
        vector_local = emitter.param_count + len(emitter.locals)
        emitter.locals.append("v128")
        body = packed_float_reduction(name, shape, vector_local)
    if body is not None:
        backend.module.uses_simd128 = True
        return backend.line_mark(fn) + body

    if types != [result] * (1 if name in {"abs", "square_root"} else 2):
        return None

    # Operand addresses are caller snapshots. Load both before storing to
    # the hidden result address, even for an overlapping destination.
    inputs = b"".join(local_get(i) + V128_LOAD for i in range(1, len(params) + 1))
    if floating and name in V128_FLOAT_OPS and module == "simd_float":
        operation = v128_op(V128_FLOAT_OPS[name][lane == "f64"])
    elif integer and name in {"saturating_add", "saturating_sub"} and module == "simd_int":
        element = INTEGER_TYPES[lane]
        if element.bits not in (8, 16):
            return None
        # The unsigned opcodes immediately follow their signed counterparts.
        signed = {"saturating_add": (0x6f, 0x8f), "saturating_sub": (0x72, 0x92)}
        operation = v128_op(signed[name][element.bits == 16] + int(not element.signed))
    elif integer and name in {"wrapping_sub", "wrapping_mul"} and module == "simd_int":
        bits = INTEGER_TYPES[lane].bits
        if name == "wrapping_sub":
            operation = v128_op({8: 0x71, 16: 0x91, 32: 0xb1, 64: 0xd1}[bits])
        elif bits == 8:
            # There is no i8x16.mul. Widen each half to unsigned 16-bit
            # products, then shuffle out just the low byte of each one.
            # Signed and unsigned products agree modulo 256.
            operation = (v128_op(0x9e) + inputs + v128_op(0x9f)
                         + v128_op(0x0d) + bytes(range(0, 32, 2)))
        else:
            operation = v128_op({16: 0x95, 32: 0xb5, 64: 0xd5}[bits])
    else:
        return None
    backend.module.uses_simd128 = True
    return backend.line_mark(fn) + local_get(0) + inputs + operation + V128_STORE


def add_offset(address, offset):
    return address if not offset else address + const(offset, "i32") + OP["i32.add"]


def indexed_offset(index64, physical_stride):
    code = index64 + OP["i32.wrap_i64"]
    if physical_stride != 1:
        code += const(physical_stride, "i32") + OP["i32.mul"]
    return code


def literal_offset(index64, physical_stride):
    """Byte offset of a literal i64 index when it can become a memarg offset, else None.

    Only a lone constant, as index_value() emits a literal, qualifies. Offset
    zero is left to tidy(), which already reduces it to the base address.
    """
    if index64[:1] not in (OP["i32.const"], OP["i64.const"]):
        return None
    try:
        instructions = _instructions(index64)
    except Unsupported:
        return None
    if instructions[0][0] == 0x42:
        if len(instructions) != 1:
            return None
    elif len(instructions) != 2 or instructions[1][2] not in (OP["i64.extend_i32_s"], OP["i64.extend_i32_u"]):
        return None
    offset = _signed_leb(instructions[0][2]) * physical_stride
    return offset if 0 < offset < FOLD_LIMIT else None


_LOADS = {name: row.wasm_load for name, row in INTEGER_TYPES.items()} | {"bool": "i32.load8_u"}
_STORES = {name: row.wasm_store for name, row in INTEGER_TYPES.items()} | {"bool": "i32.store8"}


def load(ty, offset=0):
    return memory_op(_LOADS.get(ty.name) or value_type(ty) + ".load", offset=offset)


def store(ty, offset=0):
    return memory_op(_STORES.get(ty.name) or value_type(ty) + ".store", offset=offset)


# Largest small result or padded record, in bytes, cleared with stores. memory.fill is an
# out-of-line engine call at every tier, far costlier than a few stores.
# Larger values keep the smaller fill instruction.
INLINE_ZERO_BYTES = 32
# Shortest run of equal bytes a buffer fill writes with memory.fill, not a loop.
BULK_FILL_BYTES = 16
# Constants whose stored bytes are all zero, whatever the width; -0.0 is not one.
ZERO_CONSTANTS = frozenset((const(0, "i32"), const(0, "i64"), const(0.0, "f32"), const(0.0, "f64")))
# Aggregate sizes copied as one load and one store instead of memory.copy.
WORD_COPIES = {1: ("i32.load8_u", "i32.store8"), 2: ("i32.load16_u", "i32.store16"),
               4: ("i32.load", "i32.store"), 8: ("i64.load", "i64.store")}


def zero_stores(address, size, limit=INLINE_ZERO_BYTES):
    """Stores clearing `size` bytes at a local plus constant offsets, or None.

    Only an address that is one local.get followed by constant additions is
    accepted: it is free of effects, so it can be repeated for every store."""
    if size > limit:
        return None
    try:
        instructions = _instructions(address)
    except Unsupported:
        return None
    if not instructions or instructions[0][0] != LOCAL_GET or len(instructions) % 2 != 1:
        return None
    offset = 0
    for constant, add in zip(instructions[1::2], instructions[2::2]):
        if constant[0] != 0x41 or add[0] != 0x6a:
            return None
        value = shift = 0
        for byte in constant[2][1:]:
            value |= (byte & 0x7f) << shift
            shift += 7
        if byte & 0x40:
            return None
        offset += value
    if offset + size >= 1 << 32:
        return None
    base, code, done = instructions[0][2], b"", 0
    for width, op, valtype in ((8, "i64.store", "i64"), (4, "i32.store", "i32"),
                               (2, "i32.store16", "i32"), (1, "i32.store8", "i32")):
        while size - done >= width:
            code += base + const(0, valtype) + memory_op(op, offset=offset + done)
            done += width
    return code


def tag_is(records, ty, tag):
    """Code that turns an enum address on the stack into its variant test."""
    niche = niche_tag(records[ty.name])
    if not niche:
        return load(Ty("u32")) + const(tag, "i32") + OP["i32.eq"]
    return load(Ty("u32")) + niche_variant_test(tag, niche)


def niche_variant_test(tag, niche):
    # SPEC "Niche enum layout": the all-ones id word is the empty variant.
    return const(-1, "i32") + OP["i32.ne" if tag == niche else "i32.eq"]


def enum_payload(layout, tag):
    """Offset of a variant's payload, or of a field of a result held by catch |e|.

    Its failed word is the error code, which is also the whole value of an
    error enum without data, so that value is read in place."""
    if type(tag) is int: return layout.offset("payload", "v_" + str(tag))
    if tag == "value": return layout.offset("value")
    return layout.offset("failed")


def trap_if(condition, trap=OP["unreachable"]):
    return condition + OP["if"] + BLOCK_VOID + trap + OP["end"]


RAW_POINTER_ATTRS = frozenset(("raw_source", "raw_read", "raw_write", "raw_offset"))


def private_records(index, taken, records, owns):
    """Integer records held in the caller's own mutable frame slots."""
    result = set()
    for node in index.binds:
        if (not node.attrs.get("mutable") or node.attrs.get("borrow_alias")
                or node.attrs.get("arena_backing_storage") or "binding" not in node.attrs
                or node.attrs["binding"] in taken):
            continue
        record = records.get(node.attrs.get("resolved", VOID).name)
        if (record and record.kind == "type" and record.children
                and all(field.attrs["type"].name in INTEGER_TYPES for field in record.children)
                and not owns(node.attrs["resolved"])):
            result.add(node.attrs["binding"])
    return result


def reads_private_record(fn, args, private, ir):
    """Can a leaf read the last by-value operand directly from its caller?

    The last operand has no later evaluation to survive. Earlier arguments
    are shared places. The leaf has no writes, address-taking operations or
    other calls through which it could observe the address or change the
    record. This covers cursor readers even when the caller assigns the
    next cursor back to the same place after the call returns.
    """
    if not args or len(args) != len(fn.attrs["params"]):
        return False
    actual = args[-1]
    if (actual.kind != "name" or actual.attrs.get("binding") not in private
            or fn.attrs.get("using") or not fn.children):
        return False
    params = fn.attrs["params"]
    last = params[-1]
    if (last.attrs["mutable"] or last.attrs.get("readonly") or last.attrs["type"] != actual.attrs["resolved"]
            or any(not p.attrs.get("readonly") or p.attrs["mutable"] or a.kind != "name"
                   or a.attrs.get("binding") in (None, actual.attrs["binding"])
                   for p, a in zip(params[:-1], args[:-1]))):
        return False
    return record_reader_body(fn, ir)


def record_reader_body(fn, ir, *, only_return=None):
    """No mutation, address escape or calls except the built-in byte search."""
    for node in nodes(fn.children):
        if node.kind == "return" and only_return is not None and node is not only_return:
            return False
        if node.kind == "call":
            name, _ = ir.call_parts(node)
            if name != "bytes_find" or name in ir.functions:
                return False
        elif node.kind not in {"return", "bind", "binary", "member", "name", "literal", "slice", "record"}:
            return False
        if node.kind == "bind" and (node.attrs.get("borrow_alias")
                                    or node.attrs.get("resolved", VOID).name not in INTEGER_TYPES):
            return False
    return True


def forwarded_record(fn, parameter, ir):
    """Is the sole use of this non-owning record a by-value move?

    A move counts as taking the address, but for a non-owner it reads a
    snapshot and clear() emits nothing. Keep that snapshot at the forwarding
    call, so paths returning earlier never copy the incoming record. Require
    the exact binding and reject any other use, including a loan or raw cast.
    """
    ty = parameter.attrs["type"]
    record = ir.records.get(ty.name)
    if not record or record.kind != "type" or not all(
            field.attrs["type"].name in INTEGER_TYPES for field in record.children):
        return False
    binding = parameter.attrs["binding"]
    uses = 0
    forwarded = False
    for node in nodes(fn.children):
        if node.kind == "name" and node.attrs.get("binding") == binding:
            uses += 1
            if uses > 1:
                return False
        elif node.kind == "call":
            name, args = ir.call_parts(node)
            target = ir.functions.get(name)
            if not target or not target.children or target.attrs.get("using"):
                continue
            for arg, param in zip(args, target.attrs["params"]):
                if (arg.kind == "prefix" and arg.value == "move" and arg.children[0].kind == "name"
                        and arg.children[0].attrs.get("binding") == binding
                        and not param.attrs["mutable"] and not param.attrs.get("readonly")
                        and param.attrs["type"] == ty):
                    forwarded = True
    return forwarded and uses == 1


def cacheable_mutable_scalar(fn, binding):
    """Whether a mutable scalar parameter is only read, assigned, or lent to a call.

    Then its value can live in a local between calls: no other place in this
    function holds its address."""
    pending = [(node, None) for node in fn.children]
    while pending:
        node, parent = pending.pop()
        if node.attrs.get("borrow_alias"):
            return False
        if node.kind == "cast" and "raw_source" in node.attrs:
            # ptr.of reads and writes the frame slot, so a cached copy would go stale.
            root = node.children[0]
            while root.kind in {"member", "index"}: root = root.children[0]
            if root.attrs.get("binding") == binding:
                return False
        if node.kind == "prefix" and node.value in {"mut", "move", "ref"}:
            target = node.children[0]
            if target.attrs.get("binding") == binding and not (
                    node.value == "mut" and parent is not None and parent.kind == "call"):
                return False
        for child in (*expression_children(node), *node.attrs.get("body", ()), *node.attrs.get("else", ())):
            pending.append((child, node))
    return True


def cacheable_buffer_parameter(fn, binding, index, *, read_iteration=False):
    """The caller lends a descriptor whose fields cannot change.

    Accept indexed element accesses, length reads and optionally
    iteration by value through a shared slice. Restrict the
    body to leaf computations without raw address casts, loans, moves or
    calls except built-in wrapping arithmetic and constant error exits.
    """
    for use in index.uses:
        if use.kind != "call" or "indirect" in use.attrs: return False
        callee = use.attrs.get("callee")
        if callee in {"int.wrapping_add", "int.wrapping_mul", "int.wrapping_sub"}: continue
        # A payload-free variant lowers to a constant error code. Although
        # represented as a call in the IR, this exit cannot return to the loop.
        if callee == "fail" and len(use.children) == 2:
            error = use.children[1]
            if error.kind == "variant" and not error.children: continue
        return False
    return descriptor_untouched(fn, binding, read_iteration=read_iteration)


def matched_byte_search(ir, source):
    """Recognize the complete checked index_of_from or split_once wrapper."""
    if source.kind != "call" or "bytes_find" in ir.functions:
        return None
    name, args = ir.call_parts(source)
    split = name.endswith("__split_once")
    if split:
        if len(args) != 2 or args[0].kind != "name" or args[1].kind != "literal":
            return None
    elif (not name.endswith("__index_of_from") or len(args) != 3 or args[0].kind != "slice"
          or args[1].kind != "literal" or args[2].kind != "name"):
        return None
    from crank_lang.frontend.frontend import core_module_path
    fn = ir.functions.get(name)
    if (not fn or not fn.attrs.get("core_module") or core_module_path(fn.token) != "bytes"
            or fn.attrs.get("using") or len(fn.children) != 3):
        return None
    params = fn.attrs["params"]
    view = Ty("slice", Ty("u8"))
    types = [view, Ty("u8")] if split else [view, Ty("u8"), Ty("usize")]
    if ([a.attrs["resolved"] for a in args] != types or [p.attrs["type"] for p in params] != types
            or any(p.attrs["mutable"] or p.attrs.get("readonly") for p in params)):
        return None
    result = ir.records.get(source.attrs["resolved"].name)
    if not result or result.kind != "enum" or len(result.children) != 2:
        return None
    payload = result.children[1].attrs["type"] if split else Ty("usize")
    if [(v.value, v.attrs["type"]) for v in result.children] != [("None", VOID), ("Some", payload)]:
        return None
    # Match bindings, including argument and field order. An edited library
    # with a different check, slice boundary or effect keeps the call.
    bind, guard, found = fn.children

    def shape(n):
        if n.attrs.get("else"):
            return None
        value = n.attrs.get("binding", n.value) if n.kind == "name" else n.attrs.get("tag", n.value)
        fields = ((key, shape(item)) for key, item in n.attrs.get("fields", {}).items())
        return (n.kind, value, *map(shape, n.children), *map(shape, n.attrs.get("body", ())), *fields)

    data, byte = [("name", p.attrs["binding"]) for p in params[:2]]
    at = ("name", bind.attrs.get("binding"))
    length = ("member", "len", data)
    start = ("literal", 0) if split else ("name", params[2].attrs["binding"])
    if (shape(bind) != ("bind", bind.value, ("call", None, ("name", "bytes_find"), data, byte, start))
            or shape(guard) != ("if", None, ("binary", ">=", at, length), ("return", None, ("variant", 1)))):
        return None
    value = at
    if split:
        pair = ir.records.get(payload.name)
        if (not pair or pair.kind != "type" or
                [(f.value, f.attrs["type"]) for f in pair.children] != [("left", view), ("right", view)]):
            return None
        value = ("record", payload.name,
                 ("left", ("slice", None, data, ("literal", 0), at)),
                 ("right", ("slice", None, data, ("binary", "+", at, ("literal", 1)), length)))
    if shape(found) != ("return", None, ("variant", 2, value)):
        return None
    if split:
        # Reuse the checked literal zero of the intrinsic call.
        args = [*args, bind.children[0].children[3]]
    return args, split


def searched_slices(fn, index, shared):
    """Immutable slice parameters used by both bytes_find and subslicing."""
    searched = {call.children[1].attrs.get("binding") for call in index.uses
                if call.kind == "call" and call.attrs.get("callee") == "bytes_find"
                and len(call.children) == 4 and call.children[1].kind == "name"}
    searched.intersection_update(shared)
    if not searched:
        return ()
    return {node.children[0].attrs["binding"] for node in nodes(fn.children)
            if node.kind == "slice" and node.children[0].kind == "name"
            and node.children[0].attrs.get("binding") in searched}


def loop_slice_bindings(fn, *, no_trap=False, buffer_indexes=None):
    """Find repeated slice reads and, optionally, buffer indexing in loops.

    Under --no-trap, also track slice guards outside loops.
    """
    # A local needs a loop *inside* its lifetime. Reading a fresh view
    # once per iteration would pay for both loads on every trip.
    used, declared = {}, {}
    # One end marker per loop keeps the depth without pairing every
    # operand with its depth or building generators for absent blocks.
    pending = list(fn.children)
    pop, extend = pending.pop, pending.extend
    depth = 0
    while pending:
        node = pop()
        if node is None:
            depth -= 1
            continue
        kind, attrs, children = node.kind, node.attrs, node.children
        if kind == "bind" and attrs["resolved"].name == "slice":
            declared[attrs.get("binding")] = depth
        if kind in {"while", "for"}:
            depth += 1
            pending.append(None)
        if ((depth or no_trap) and (kind == "index" or (kind == "member" and node.value == "len"))
                or kind == "for" and not (attrs["mutable"] or attrs.get("borrow_alias"))):
            source = children[0]
            if source.kind == "name" and source.attrs["resolved"].name == "slice":
                binding = source.attrs["binding"]
                if depth > used.get(binding, -1):
                    used[binding] = depth
            elif (buffer_indexes is not None and depth and kind == "index"
                    and source.kind == "name" and source.attrs["resolved"].name == "buffer"):
                buffer_indexes.add(source.attrs.get("binding"))
        if kind == "call" or "fields" in attrs:
            children = expression_children(node)
        if children: extend(children)
        if "body" in attrs: extend(attrs["body"])
        if "else" in attrs: extend(attrs["else"])
    return {binding for binding, depth in used.items() if depth > declared.get(binding, -1)}


def masked_limit(node):
    """K when `node` is an unsigned usize `x & K` (possibly a widening cast of one), else None.

    An unsigned `x & K` is at most K, and widening to usize cannot change it."""
    masked = node.children[0] if node.kind == "cast" and len(node.children) == 1 else node
    if not (masked.kind == "binary" and masked.value == "&" and node.attrs["resolved"].name == "usize"
            and masked.attrs["resolved"].name in UNSIGNED_INTEGERS):
        return None
    masks = [side.value for side in masked.children if side.kind == "literal"
             and isinstance(side.value, int) and not isinstance(side.value, bool) and side.value >= 0]
    return min(masks) if masks else None


def call_cycle_functions(ir, graph=None):
    """Functions that can re-enter themselves, and their callers (a superset).

    graph is a HostUses that knows the functions of ir; only its calls count. A function that the
    backend added to destroy a value has an empty body, so no calls, and graph may not know it.
    Kahn elimination removes functions whose callees all terminate the graph;
    what remains reaches a call cycle.
    """
    from crank_lang.semantics.host_uses import HostUses
    graph = graph or HostUses(ir)
    calls = {name: {edge.target for edge in graph.direct(name)[1]
                    if edge.node.kind == "call" and edge.node.children[0].value == edge.target and edge.target in ir.functions}
             if name in graph.ir.functions else set() for name in ir.functions}
    callers = {name: set() for name in calls}
    for caller, targets in calls.items():
        for target in targets:
            callers[target].add(caller)
    remaining = {name: len(targets) for name, targets in calls.items()}
    finished = [name for name, count in remaining.items() if not count]
    while finished:
        for caller in callers[finished.pop()]:
            remaining[caller] -= 1
            if not remaining[caller]:
                finished.append(caller)
    return {name for name, count in remaining.items() if count}


def without_frame(code, saved_sp, frame, stack_global):
    """Remove every stack-pointer restore, or return None if any other use remains.

    Only called for a body that requested no frame slot. The epilogue is the
    sole reader of saved_sp and the sole writer of the stack pointer, so after
    removing each "local.get saved_sp; global.set sp" pair nothing may still
    name either local or the global; otherwise the frame is kept.
    """
    try:
        instructions = _instructions(code)
    except Unsupported:
        return None
    out, index = bytearray(), 0
    while index < len(instructions):
        op, immediate, raw = instructions[index]
        if (op == LOCAL_GET and immediate == saved_sp and index + 1 < len(instructions)
                and instructions[index + 1][0] == GLOBAL_SET and instructions[index + 1][1] == stack_global):
            index += 2
            continue
        if LOCAL_GET <= op <= LOCAL_TEE and immediate in (saved_sp, frame):
            return None
        if op in (GLOBAL_GET, GLOBAL_SET) and immediate == stack_global:
            return None
        out += raw
        index += 1
    return bytes(out)


class HeldResult:
    """An E!T binding kept in locals: the error code, 0 for none, the value, and the word of an error with data."""
    def __init__(self, code, value, data=None): self.code, self.value, self.data = code, value, data


def try_only_bindings(fn):
    """Bindings of fn read only as try name or try move name."""
    seen, other = set(), set()
    def walk(node, under_try):
        if not hasattr(node, "kind"):
            return
        if node.kind == "name" and "binding" in node.attrs:
            (seen if under_try else other).add(node.attrs["binding"])
        is_try = node.kind == "prefix" and node.value == "try"
        moved = node.kind == "prefix" and node.value == "move" and under_try
        # handle catch literal reads only the failed flag and the value.
        probed = node.kind == "binary" and node.value == "catch" and node.children[1].kind == "literal"
        for index, child in enumerate(node.children):
            walk(child, ((is_try or moved) and child.kind in {"name", "prefix"}) or (probed and index == 0 and child.kind == "name"))
        for key, value in node.attrs.items():
            items = value if isinstance(value, list) else value.values() if isinstance(value, dict) else [value]
            for item in items:
                if hasattr(item, "kind"):
                    walk(item, False)
                elif isinstance(item, list):
                    for inner in item: walk(inner, False)
    for statement in fn.children:
        walk(statement, False)
    return seen - other

# The reads that build a whole Error!Buffer(u8) at the address they are given.
READ_ALL_INTRINSICS = {"read_stdin", "allocator_read_stdin", "allocator_read_file"}


class MemoryEmitter(FunctionEmitter):
    word_sum = False

    def __init__(self, backend, fn):
        self.backend, self.fn = backend, fn
        # Set by the backend before generate(): the frame may be dropped when
        # no slot was requested. frameless reports whether it was.
        self.elide_frame = False
        self.frameless = False
        self.frame_used = False
        self.params = fn.attrs["params"]
        self.param_count = len(backend.signature(fn)[0])
        # ires: this function returns its error result by the internal
        # convention. raw_call: the call whose failed flag stays on the stack.
        self.ires = id(fn) in backend.internal_result_ids
        self.raw_call = None
        self.locals, self.labels, self.env = [], [], {}
        # env holds either a Wasm local index or bytecode for a memory address.
        # Both survive the shallow environment snapshot used by deferred calls.
        index = FunctionIndex(fn)
        self.address_taken = address_taken_bindings(fn, backend.ir, index=index)
        self.private_records = private_records(index, self.address_taken, backend.ir.records, self.owns)
        # Bindings no index fact may rest on (see address_taken_bindings).
        # The persistent query only leaves places out, so nothing taken means nothing blocks.
        self.fact_blockers = address_taken_bindings(fn, backend.ir, persistent=True) if self.address_taken else set()
        self.slice_fields = {}
        # Synthetic match binding -> (length, optional split data pointer).
        self.search_views = {}
        self.call_uses = index.uses
        if self.backend.audit_ir:
            self.checked_slice_fields = {}
        # (slice, index, k) triples with `index + k` known below the length,
        # and lets bound to `slice.len - index`.
        self.proven, self.pending_loop_facts, self.bound_aliases = set(), None, {}
        # (array, index, k) binding triples whose element address is held in a
        # local: the index is proven in range and unwritten since.
        self.element_addresses = {}
        # A propagated slab push can leave both its immutable Id and its
        # element address in locals. Key by binding, never by source spelling.
        self.pushed_ids, self.slab_addresses = {}, {}
        # Immutable usize lets bound to `x & K`: binding -> K (see masked_limit).
        self.masked_bindings = {}
        if backend.audit_ir:
            self.audited_bound_declarations = {}
        self.stable_views = {binding for binding, ty in stable_view_bindings(fn, self.address_taken, index).items()
                             if not self.owns(ty)}
        # Mutable slice parameters may also qualify after descriptor_untouched.
        # Without a candidate, skip the loop walk entirely.
        loop_slices = set()
        # A buffer is borrowed from the caller, unlike a copied slice. Keep
        # cached descriptor loads outside slice_fields and all bounds proofs.
        self.buffer_fields = {}
        buffer_indexes = None
        scan = bool(self.stable_views)
        for parameter in self.params:
            attrs = parameter.attrs
            if attrs["type"].name == "slice":
                scan = True
            elif attrs["type"].name == "buffer" and attrs["mutable"]:
                buffer_indexes = set()
                break
        if scan or buffer_indexes is not None:
            loop_slices = loop_slice_bindings(fn, no_trap=self.backend.no_trap, buffer_indexes=buffer_indexes)
        self.loop_views = loop_slices & self.stable_views
        # Immutable slice parameters: the caller's shared borrow lasts for the
        # whole call and the checker rejects any aliasing mutable access
        # (E-copy at the call site), so their elements never change here.
        self.shared_params = {p.attrs["binding"] for p in self.params
                              if p.attrs["type"].name == "slice" and not p.attrs["mutable"]
                              and not p.attrs.get("readonly") and p.attrs["binding"] not in self.address_taken}
        # A scan and split can reuse the same stable caller snapshot,
        # even if the scanning loop is inside the intrinsic.
        if self.shared_params and "bytes_find" not in backend.ir.functions:
            loop_slices.update(searched_slices(fn, index, self.shared_params))
        quiet = not fn.attrs.get("using") and all(
            p.attrs.get("readonly") or not (p.attrs["mutable"] or is_aggregate(p.attrs["type"])) for p in self.params)
        self.quiet_refs = {p.attrs["binding"] for p in self.params
                           if quiet and p.attrs.get("readonly") and not p.attrs["mutable"]}
        self.frozen = set()
        self.debug_frame = False
        if backend.audit_ir:
            self.audit_slots = []
        self.frame_size = 0
        self.frame_alignment = ALIGNMENT  # above ALIGNMENT only for an align(N) field wider than it
        self.frame = self.local(Ty("u32"))
        self.setup = b""
        self.cleanup = CleanupScheduler()
        self.failing = "destroys" in fn.attrs  # or in the cleanup of an exit that propagates an error
        self.cleanup.push()
        self.loop_depths = []
        self.bindings = {}
        self.taken_held = set()  # results whose owner take_held replaced
        self.capabilities = []
        self.param_caches = {}
        if fn.attrs.get("using"):
            self.capabilities.append((fn.attrs["using"], local_get(self.param_count - 1)))
        first = int(is_aggregate(fn.attrs["return"]) and not self.ires)
        for i, p in enumerate(self.params, first):
            ty = p.attrs["type"]
            if (p.attrs["mutable"] and not p.attrs.get("readonly") and ty.name in SCALARS
                    and cacheable_mutable_scalar(fn, p.attrs["binding"])):
                # The checker rejects aliasing mutable access, so only a call
                # can observe or change the caller's storage: keep the value
                # in a local and synchronise around calls and before returning.
                cache = self.local(ty)
                self.env[p.value] = cache
                self.param_caches[cache] = (i, ty)
                read = self.backend.load(ty)
                self.setup += (local_get(i) + read + local_set(cache)
                               + self.backend.location_mark(self.fn, "cache_ready", cache))
                if self.backend.dwarf_slots is not None:
                    from crank_lang.backends.direct_wasm.wasm_dwarf import CachedScalar
                    self.backend.dwarf_slots[id(p)] = CachedScalar(ty.name, cache, read, local_get(cache) + store(ty))
            elif p.attrs.get("readonly") or (p.attrs["mutable"] and ty.name != "slice"):
                self.env[p.value] = local_get(i)
                if (ty.name == "buffer" and p.attrs["mutable"] and not p.attrs.get("readonly")
                        and ty.elem.name in INTEGER_TYPES and p.attrs["binding"] in buffer_indexes
                        and p.attrs["binding"] not in self.address_taken
                        and cacheable_buffer_parameter(fn, p.attrs["binding"], index)):
                    self.setup += self.slice_setup(p, ty, local_get(i))
            elif self.can_promote(p, ty):
                self.env[p.value] = i
            elif (ty.name == "slice" and not p.attrs["mutable"] and not p.attrs.get("readonly")
                    and not self.owns(ty) and p.attrs["binding"] not in self.address_taken
                    and (p.attrs["binding"] in loop_slices or p.attrs["binding"] in self.stable_views)):
                # Internal call lowering passes an immutable slice argument as
                # the address of a caller-frame descriptor: either a snapshot
                # staged before later operands are evaluated, or the storage of
                # a stable view binding. Neither is rewritten while the caller is
                # suspended in this call, so reuse it instead of copying.
                self.env[p.value] = local_get(i)
                if p.attrs["binding"] in loop_slices:
                    self.setup += self.slice_setup(p, ty, local_get(i))
            elif (is_aggregate(ty) and ty.name != "slice" and not p.attrs["mutable"]
                    and not self.owns(ty) and (p.attrs["binding"] not in self.address_taken
                                               or forwarded_record(fn, p, backend.ir))):
                # An immutable aggregate argument arrives as the address of a
                # caller temporary (a snapshot, call result or literal slot)
                # that nothing rewrites while the caller is suspended in this
                # call, and this function cannot assign the parameter: read
                # it where it lies instead of copying it into the frame.
                self.env[p.value] = local_get(i)
            elif (is_aggregate(ty) and ty.name != "slice" and not p.attrs["mutable"]
                    and self.owns(ty)):
                # An owned argument arrives in a slot the caller has handed
                # over (its staged owner is dropped, or the slot is a snapshot
                # of a cleared source) and never reads again: own it there.
                # Taking its address (move, mut) reaches memory either way.
                address = local_get(i)
                self.env[p.value] = address
                self.cleanup.current.add_owner(address, ty)
                self.bindings[p.attrs["binding"]] = address
            else:
                # Slice descriptors copy even for mutable parameters; their data
                # pointer still refers to the caller's backing storage.
                address = self.slot(ty)
                self.env[p.value] = address
                self.setup += self.write(address, local_get(i), ty)
                if (ty.name == "slice" and not p.attrs.get("readonly") and not self.owns(ty)
                        and p.attrs["binding"] in loop_slices and p.attrs["binding"] not in self.address_taken
                        and descriptor_untouched(fn, p.attrs["binding"])):
                    # Only element accesses and `.len` use the binding, so the
                    # copied descriptor never changes: hold its fields in locals.
                    self.setup += self.slice_setup(p, ty, local_get(i))
                if self.owns(ty):
                    self.cleanup.current.add_owner(address, ty)
                    self.bindings[p.attrs["binding"]] = address

            if (self.backend.dwarf_slots is not None and is_aggregate(ty)
                    and self.env[p.value] == local_get(i) and not self.owns(ty)):
                # By-value parameters can either keep the caller's snapshot
                # or use a new descriptor in the frame. Only mark the former.
                from crank_lang.backends.direct_wasm.wasm_dwarf import DIRECT_ADDRESS
                self.backend.dwarf_slots[id(p)] = DIRECT_ADDRESS

    def element_alias(self, binding, ty):
        """An immutable aggregate bound straight from an element of a shared slice parameter."""
        init = binding.children[0]
        if (binding.attrs.get("mutable") or not is_aggregate(ty) or self.owns(ty)
                or binding.attrs.get("arena_backing_storage") or binding.attrs["binding"] in self.address_taken
                or init.kind != "index" or init.attrs["resolved"] != ty):
            return False
        source = init.children[0]
        return source.kind == "name" and source.attrs.get("binding") in self.shared_params

    def plain_alias(self, binding, ty):
        """An immutable plain aggregate read from storage that cannot change in this call.

        The storage is an element of a ref parameter of a function whose other
        parameters are all scalars and that uses no capability, so neither the
        body nor any callee holds a writable path to it, or a field of a
        binding already bound this way.
        """
        init = binding.children[0]
        if (binding.attrs.get("mutable") or not is_aggregate(ty) or self.owns(ty)
                or binding.attrs.get("arena_backing_storage") or binding.attrs["binding"] in self.address_taken
                or init.kind not in {"index", "member"} or init.attrs.get("resolved") != ty):
            return False
        source = init.children[0]
        if source.kind != "name":
            return False
        if init.kind == "member":
            return source.attrs.get("binding") in self.frozen
        return source.attrs.get("binding") in self.quiet_refs

    def niche_literal(self, n, target):
        """Whether n is a niche enum literal of type target, which is one u32 word."""
        if n.kind != "variant" or n.attrs["resolved"] != target or target.name not in self.backend.ir.records:
            return False
        record = self.backend.ir.records[target.name]
        niche = niche_tag(record)
        if not niche or self.layout(target).size != 4 or self.layout(target).offset("payload", "v_" + str(niche)):
            return False
        return n.attrs["tag"] != niche or (
            len(n.children) == 1 and n.children[0].attrs["resolved"] == record.children[niche - 1].attrs["type"]
            and not is_aggregate(n.children[0].attrs["resolved"]))

    def niche_word(self, n):
        """The word of a niche enum literal accepted by niche_literal."""
        niche = niche_tag(self.backend.ir.records[n.attrs["resolved"].name])
        return self.expr(n.children[0]) if n.attrs["tag"] == niche else const(-1, "i32")

    def can_promote(self, binding, ty):
        # A reference is an address: like a scalar, it lives in a local.
        return (not binding.attrs.get("readonly") and (ty.name in SCALARS or ty.name == "ref")
                and binding.attrs["binding"] not in self.address_taken)

    def local(self, ty):
        index = self.param_count + len(self.locals)
        self.locals.append("i32" if is_aggregate(ty) else value_type(ty))
        return index

    def layout(self, ty):
        return self.backend.layouts.layout(ty, "wasm32")

    def slot(self, ty, alignment=None):
        layout = self.layout(ty)
        self.frame_used = True
        offset = align(self.frame_size, alignment or layout.alignment)
        self.frame_alignment = max(self.frame_alignment, alignment or layout.alignment)
        if self.backend.audit_ir:
            self.audit_slots.append((offset, layout.size, alignment or layout.alignment))
        self.frame_size = offset + layout.size
        if self.frame_size >= 1 << 32:
            self.backend.fail(self.fn, "function frame exceeds wasm32 address space")
        return add_offset(local_get(self.frame), offset)

    def store_value(self, ty):
        """Write the value on the stack to the address beneath it."""
        if is_aggregate(ty):
            size = self.layout(ty).size
            # A word-sized aggregate moves as one load and one store; the
            # source address on the stack becomes the loaded word.
            if size in WORD_COPIES:
                return memory_op(WORD_COPIES[size][0]) + memory_op(WORD_COPIES[size][1])
            return const(size, "i32") + memory_copy()
        return store(ty)

    def write(self, destination, value, ty):
        return destination + value + self.store_value(ty)

    def read(self, address, ty):
        if ty == VOID:
            return b""
        if not is_aggregate(ty):
            return address + self.backend.load(ty)
        snapshot = self.slot(ty)
        return self.write(snapshot, address, ty) + snapshot

    def scratch_address(self, which):
        """One of two i32 scratch locals for self-contained sequences.

        Each use sets the local and reads it back before any other code runs,
        so every sequence in the function can share the same two locals."""
        scratch = self.__dict__.setdefault("move_scratch", [])
        while len(scratch) <= which:
            scratch.append(self.local(Ty("u32")))
        return scratch[which]

    def zero(self, address, ty, stores=False):
        size = self.layout(ty).size
        code = zero_stores(address, size) if stores else None
        if code is not None:
            return code
        return address + const(0, "i32") + const(size, "i32") + memory_fill()

    def zero_around(self, address, ty, start, length):
        """Clear every byte of `ty` at `address` outside [start, start + length).

        The caller writes that range in full, so only the bytes around it need
        clearing; each gap is cleared with stores when it is small enough,
        otherwise the whole value is cleared once."""
        size = self.layout(ty).size
        code = b""
        for offset, gap in ((0, start), (start + length, size - start - length)):
            if gap <= 0:
                continue
            part = zero_stores(add_offset(address, offset), gap)
            if part is None:
                return self.zero(address, ty, stores=True)
            code += part
        return code

    def zero_except(self, address, ty, written):
        """Stores clearing every byte of `ty` at `address` outside `written`, or None.

        `written` lists (start, length) ranges the caller stores in full on
        the same path, so together the stores define every byte of the value
        and no memory.fill is needed, whatever the value's size."""
        size, cursor, code = self.layout(ty).size, 0, b""
        for start, length in sorted(written) + [(size, 0)]:
            if start < cursor:
                return None
            if start > cursor:
                part = zero_stores(add_offset(address, cursor), start - cursor, limit=size)
                if part is None:
                    return None
                code += part
            cursor = start + length
        return code

    def write_success(self, result, ty, payload):
        # Evaluate before touching the destination: the expression can call,
        # propagate an error, or depend on a value that cleanup will mutate.
        if ty.elem == VOID:
            return payload + self.zero(result, ty, stores=True)
        offset = self.layout(ty).offset("value")
        value = add_offset(result, offset)
        # The value store or copy below writes every byte of its field.
        clear = self.zero_around(result, ty, offset, self.layout(ty.elem).size)
        if len(payload) == 2 and payload[0] == LOCAL_GET:
            # A bare local read has no effects and nothing here writes locals.
            return clear + self.write(value, payload, ty.elem)
        code, slot = self.capture(payload, ty.elem)
        return code + clear + self.write(value, local_get(slot), ty.elem)

    def adapt(self, value, source, target):
        """Adapt a pre-evaluated value, preserving recursively typed successes."""
        if source == target:
            return value
        if target.name == "error":
            payload = self.adapt(value, source, target.elem)
            result = self.slot(target)
            return self.write_success(result, target, payload) + result
        if source.name == target.name == "array" and source.size == target.size:
            code, original = self.capture(value, source)
            result = self.slot(target)
            index = self.local(Ty("usize"))
            code += self.zero(result, target) + const(0, "i64") + local_set(index)
            code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
            code += local_get(index) + const(target.size, "i64") + OP["i64.ge_u"] + OP["br_if"] + uleb(1)
            item = self.read(self.element(local_get(original), source, local_get(index)), source.elem)
            adapted = self.adapt(item, source.elem, target.elem)
            code += self.write(self.element(result, target, local_get(index)), adapted, target.elem)
            code += local_get(index) + const(1, "i64") + OP["i64.add"] + local_set(index)
            return code + OP["br"] + uleb(0) + OP["end"] + OP["end"] + result
        self.backend.fail(self.fn, f"unsupported value adaptation from {source} to {target}")

    def expression_as(self, node, target):
        if target.name == "slice":
            return self.borrow(node, target)
        return self.adapt(self.expr(node), node.attrs["resolved"], target)

    def write_code(self, result, ty, code, data=None):
        """Store a typed failure: the error code, evaluated before the result is touched, and the local with its data."""
        part, tag = self.capture(code, Ty("u32"))
        part += self.zero(result, ty, stores=True) + result + local_get(tag) + store(Ty("u32"), self.layout(ty).offset("failed"))
        return part if data is None else part + wasm_error_data.store_word(self.backend, ty.size, result, self.layout(ty), local_get(data))

    def carries_data(self, ty):
        return result_carries_data(self.backend.ir.records, ty)

    def returned_data(self):
        """Code taking the data of a failed internal result from its global, and the local that holds it."""
        return self.capture(global_get(self.backend.result_globals["i64"]), Ty("u64"))

    def publish_data(self, data):
        return b"" if data is None else local_get(data) + global_set(self.backend.result_globals["i64"])

    def error_code(self, call):
        """The u32 code that a fail leaves with, a constant for a variant constructor, and the local
        that this code fills with the data of the error, or None."""
        value = self.backend.ir.call_parts(call)[1][0]
        enum = value.attrs["resolved"]
        if not carries_data(self.backend.ir.records, enum): return self.plain_error_code(call, value), None
        if value.kind == "variant" and not value.children: return self.plain_error_code(call, value), None
        tag = value.attrs["tag"] if value.kind == "variant" else None
        if tag is not None and value.children[0].kind == "record":
            code, data = self.capture(self.literal_word(value.children[0]), Ty("u64"))
            return code + self.plain_error_code(call, value), data
        code, address = self.capture(self.expr(value), enum)
        part, data = self.capture(wasm_error_data.packed(self.backend, enum, local_get(address), tag), Ty("u64"))
        return code + part + self.included_code(call, local_get(address) + load(Ty("u32"))), data

    def literal_word(self, record):
        """The i64 word of an error written out in a fail. No enum value is built, so no frame is needed for one."""
        code, fields = b"", {}
        for name, operand in record.attrs["fields"].items():  # in source order
            ty = operand.attrs["resolved"]
            if ty.name not in self.backend.ir.records: value = self.expr(operand)
            elif operand.kind == "variant": value = const(operand.attrs["tag"], "i32")
            else: value, ty = self.expr(operand) + load(Ty("u32")), Ty("u32")
            part, fields[name] = self.capture(value, Ty("u32") if ty.name in self.backend.ir.records else ty)
            code += part
        return code + wasm_error_data.packed_values(self.backend, record.attrs["resolved"], {name: local_get(at) for name, at in fields.items()})

    def plain_error_code(self, call, value):
        if value.kind == "variant":
            from crank_lang.frontend.error_handlers import mapped_code
            return const(mapped_code(call.attrs.get("error_runs", ((1, 0),)), value.attrs["tag"]), "i32")
        return self.included_code(call, self.expr(value) + load(Ty("u32")))

    def included_code(self, node, code):
        """The propagated code: the operand's, plus the offset of its run in an including enum,
        or the one code a builtin fails with."""
        if "error_code" in node.attrs: return const(node.attrs["error_code"], "i32")
        runs = node.attrs.get("error_runs", ((1, 0),))
        offset = const(runs[0][1], "i32")
        if len(runs) == 1: return code + offset + OP["i32.add"] if runs[0][1] else code
        part, tag = self.capture(code, Ty("u32"))
        for first, added in runs[1:]:
            offset = const(added, "i32") + offset + local_get(tag) + const(first, "i32") + OP["i32.ge_u"] + OP["select"]
        return part + local_get(tag) + offset + OP["i32.add"]

    def report_failure(self, node, code):
        """The report of a failed try of a test, given the code of its error."""
        from crank_lang.frontend.error_handlers import Node, report_call
        caught = node.children[1].children[1]
        slot = self.slot(caught.attrs["resolved"])
        self.env["@failure"] = slot
        return (slot + code + store(Ty("u32"))
                + self.expr(report_call(node, Node("name", node.token, "@failure", attrs=caught.attrs))))

    def return_code(self, code, site, data=None):
        """Leave the function with a failure of this code and the data in this local.

        While a binding is handed over (see hand_over_binding) the value field of
        the caller's result is that binding, which the unwind still destroys, so
        only the code before it is written; a failed result's value is never read."""
        target = self.fn.attrs["return"]
        if self.ires:
            part, tag = self.capture(code, Ty("u32"))
            return part + self.ires_finish(self.publish_data(data), local_get(tag), site, pending_first=True)
        if getattr(self, "handed_over", None) is None: part = self.write(local_get(0), self.code_value(target, code, data), target)
        else: part = local_get(0) + code + store(Ty("u32"), self.layout(target).offset("failed"))
        return part + self.emit_unwind(0, pending_first=True, site=site, edge="typed-error propagation") + self.epilogue() + OP["return"]

    def code_value(self, ty, code, data=None):
        result = self.slot(ty)
        return self.write_code(result, ty, code, data) + result

    def hand_over_binding(self, n, ty):
        """Whether bind `n` can live in the value field of the caller's result.

        The binding is a top-level `try allocator_reserve(...)` whose reserve
        builds its result in the caller's slot, and the function's one return
        is its last statement, `return move` of that binding: the success is
        then already in place and the return copies nothing. Every failure
        path in between writes only the error code, which lies before the
        value field. An error with data would write into that field."""
        target = self.fn.attrs["return"]
        if self.carries_data(target): return False
        if (self.ires or target.name != "error" or target.elem != ty or not is_aggregate(ty) or not self.owns(ty)
                or getattr(self, "handed_over", None) is not None or n.attrs.get("arena_backing_storage")
                or not any(statement is n for statement in self.fn.children)):
            return False
        init = n.children[0]
        if not (init.kind == "prefix" and init.value == "try" and init.children[0].kind == "call"
                and init.attrs.get("resolved") == ty
                and self.backend.ir.call_parts(init.children[0])[0] in {"allocator_reserve", "arena_reserve"}):
            return False
        layout = self.layout(target)
        if layout.offset("value") + self.layout(ty).size != layout.size:
            return False
        returns, pending = [], list(self.fn.children)
        while pending:
            node = pending.pop()
            if node.kind == "return":
                returns.append(node)
            pending.extend(expression_children(node))
            pending.extend(node.attrs.get("body", ()))
            pending.extend(node.attrs.get("else", ()))
        last = self.fn.children[-1]
        if len(returns) != 1 or returns[0] is not last or not last.children:
            return False
        moved = last.children[0]
        return (moved.kind == "prefix" and moved.value == "move" and moved.children[0].kind == "name"
                and moved.children[0].attrs.get("binding") == n.attrs.get("binding"))

    def reserve_result_slot(self, n, ty):
        """The caller's result slot when this reserve's binding is handed over,
        else a fresh frame slot."""
        if getattr(self, "reserve_destination", None) is n:
            self.reserve_destination = None
            return local_get(0)
        return self.slot(ty)

    def return_handed_over(self, n, ty):
        """Code returning a handed-over binding, or None for any other return.

        The value already lies in the caller's result: clear the failed flag
        and error before it and drop the binding's owner, so the unwind does
        not release what the caller now owns."""
        handed = getattr(self, "handed_over", None)
        node = n.children[0] if n.children else None
        if (handed is None or node is None or not (node.kind == "prefix" and node.value == "move")
                or node.children[0].kind != "name" or node.children[0].attrs.get("binding") != handed[0]):
            return None
        code = zero_stores(local_get(0), self.layout(ty).offset("value"), limit=self.layout(ty).size)
        if code is None:
            return None
        for scope in self.cleanup.scopes:
            scope.owners[:] = [owner for owner in scope.owners if owner.value != handed[1]]
        self.handed_over = None
        return code

    def immutable_bindings(self):
        """Bindings whose storage nothing writes while they are in scope:
        immutable lets and parameters whose address is never taken."""
        found = self.__dict__.get("immutable_binding_set")
        if found is None:
            found = {p.attrs["binding"] for p in self.params
                     if not p.attrs["mutable"] and p.attrs["binding"] not in self.address_taken}
            pending = list(self.fn.children)
            while pending:
                node = pending.pop()
                if (node.kind == "bind" and not node.attrs.get("mutable") and not node.attrs.get("borrow_alias")
                        and "binding" in node.attrs and node.attrs["binding"] not in self.address_taken):
                    found.add(node.attrs["binding"])
                pending.extend(expression_children(node))
                pending.extend(node.attrs.get("body", ()))
                pending.extend(node.attrs.get("else", ()))
            self.immutable_binding_set = found
        return found

    def stable_slice_member(self, node, target):
        """A descriptor field of an immutable local record, read by value.

        Its storage stays fixed for the duration of a call. A slice lends
        its backing bytes either way. Keep snapshots for parameters, aliases,
        nested places and owners whose cleanup can clear a field.
        """
        if node.kind != "member" or target.name != "slice" or node.attrs["resolved"] != target:
            return False
        root = node.children[0]
        if root.kind != "name":
            return False
        binding = root.attrs.get("binding")
        if binding not in self.immutable_bindings() or any(p.attrs["binding"] == binding for p in self.params):
            return False
        ty = root.attrs["resolved"]
        record = self.backend.ir.records.get(ty.name)
        return bool(record and record.kind == "type" and not self.owns(ty)
                    and any(field.value == node.value and field.attrs["type"] == target for field in record.children))

    def lends_buffer_prefix(self, fn, actuals, target):
        """Pass the data/length prefix of a private buffer to a slice reader.

        The reader can only access the elements and length. Every other
        argument is a literal or a distinct local buffer lent directly, so
        neither evaluating it nor running the leaf can replace this descriptor.
        """
        source = actuals[0]
        # An explicit view of the same place is the same borrow. Only
        # unwrap the built-in, then apply every storage and reader check.
        if (source.kind == "call" and source.attrs["resolved"] == target
                and source.attrs.get("callee") == "view" and "indirect" not in source.attrs
                and len(source.children) == 2 and source.children[0].value == "view"):
            source = source.children[1]
        ty = source.attrs["resolved"]
        if (ty.name != "buffer" or ty.size is not None or ty.elem.name not in INTEGER_TYPES
                or target != Ty("slice", ty.elem) or source.kind != "name" or self.backend.line_table
                or not fn.children or fn.attrs.get("using")):
            return None
        params = fn.attrs["params"]
        if params[0].attrs["mutable"] or params[0].attrs.get("readonly"):
            return None

        def private(node):
            binding = node.attrs.get("binding")
            return (node.kind == "name" and binding in self.bindings and binding not in self.fact_blockers
                    and not any(p.attrs["binding"] == binding for p in self.params))

        if not private(source):
            return None
        for param, other in zip(params[1:], actuals[1:]):
            expected = param.attrs["type"]
            if param.attrs.get("readonly") or expected != other.attrs["resolved"]:
                return None
            if param.attrs["mutable"]:
                if (expected.name != "buffer" or expected.elem.name not in INTEGER_TYPES or not private(other)
                        or self.bindings[other.attrs["binding"]] == self.bindings[source.attrs["binding"]]):
                    return None
            elif other.kind != "literal" or expected.name not in INTEGER_TYPES:
                return None
        buffer, view = self.layout(ty), self.layout(target)
        if view.size > buffer.offset("capacity") or any(view.offset(k) != buffer.offset(k) for k in ("data", "len")):
            return None
        readers = self.__dict__.setdefault("buffer_readers", {})
        if fn.value not in readers:
            readers[fn.value] = cacheable_buffer_parameter(
                fn, params[0].attrs["binding"], FunctionIndex(fn), read_iteration=True)
        return source if readers[fn.value] else None

    def compared_operand(self, n, settled):
        """The address equality reads for operand `n`.

        A named aggregate is read where it lies when nothing can write it
        before the comparison: it is the last operand evaluated (`settled`),
        or an immutable binding."""
        if n.kind == "name" and is_aggregate(n.attrs["resolved"]):
            storage = self.name_storage(n.value)
            if not isinstance(storage, int) and (settled or n.attrs.get("binding") in self.immutable_bindings()):
                return storage
        return self.expr(n)

    BYTE_SEQUENCES = {"array", "slice", "buffer"}

    def range_trap(self, node):
        return self.backend.trap(node, "R004", "Range is outside its backing storage")

    def index_trap(self, node):
        return self.backend.trap(node, "R004", "Index is outside its bounds")

    def payload_trap(self, node):
        return self.backend.trap(node, "R006", "Invalid enum payload access")

    def null_trap(self, node):
        return self.backend.trap(node, "R030", "Access through a pointer with no allocation")

    def range_end(self, node, base, base_type):
        """The end of a range, or the length of its captured base where an index can replace the base."""
        if node.attrs.get("base_first"): return self.length(local_get(base), base_type)
        return self.index_value(node.children[2])

    def byte_view_end(self, node, base, base_type):
        """For s[i..int.wrapping_add(i, width)] keep width on its way to the add.

        Only the same local may supply both starts. Both reads precede
        evaluation of width, which may have effects. The normal range checks
        still reject a wrapped end or an end past the backing storage.
        """
        _, start, end = node.children
        if (not node.attrs.get("base_first") and start.kind == "name"
                and end.kind == "call" and end.attrs.get("callee") == "int.wrapping_add"
                and end.attrs["resolved"].name == "usize"
                and isinstance(self.name_storage(start.value), int)):
            _, first, width = end.children
            if (first.kind == "name" and "binding" in start.attrs
                    and first.attrs.get("binding") == start.attrs["binding"]):
                operands = self.eager([first, width])
                length = self.local(Ty("usize"))
                return operands + local_tee(length) + OP["i64.add"], length
        return self.range_end(node, base, base_type), None

    def byte_view(self, node):
        """(code, data, length): a u8 sequence operand as pointer and length.

        A subslice operand s[a..b] runs the slice expression's checks in its
        order but yields s.data + a and b - a without a descriptor slot.
        Otherwise the operand's address is captured, and data and length are
        read where they are used, after both operands, as the equality helper
        would read them."""
        ty = node.attrs["resolved"]
        if node.kind == "slice":
            source, start, _ = node.children
            source_type = source.attrs["resolved"]
            if source_type.name not in self.BYTE_SEQUENCES:
                return None
            base_code = self.expr(source) if source_type.name == "slice" else self.base_place(source)
            code, base = self.capture(base_code, Ty("u32"))
            part, first = self.capture(self.index_value(start), Ty("i64")); code += part
            end, length = self.byte_view_end(node, base, source_type)
            part, last = self.capture(end, Ty("i64")); code += part
            failed = self.range_trap(node)
            # Unsigned: a negative start is past every end that fits the length.
            code += trap_if(local_get(last) + local_get(first) + OP["i64.lt_u"], failed)
            code += trap_if(local_get(last) + self.length(local_get(base), source_type) + OP["i64.gt_u"], failed)
            part, data = self.capture(self.element(local_get(base), source_type, local_get(first)), Ty("u32"))
            code += part
            if length is not None:
                return code, local_get(data), local_get(length)
            part, length = self.capture(local_get(last) + local_get(first) + OP["i64.sub"], Ty("usize"))
            return code + part, local_get(data), local_get(length)
        code, base = self.reuse(self.expr(node), Ty("u32"))
        return code, self.data(local_get(base), ty), self.length(local_get(base), ty)

    def byte_equality(self, left, right):
        """Equality of two u8 sequences without descriptor slots, or None.

        Lengths compare first; equal lengths call the word-at-a-time
        bytes_equal helper. Operands evaluate left to right as before."""
        types = left.attrs["resolved"], right.attrs["resolved"]
        if not all(ty.name in self.BYTE_SEQUENCES and ty.elem == Ty("u8") for ty in types):
            return None
        first = self.byte_view(left)
        if first is None:
            return None
        second = self.byte_view(right)
        if second is None:
            return None
        (left_code, left_data, left_length), (right_code, right_data, right_length) = first, second
        code = left_code + right_code
        part, length = self.reuse(left_length, Ty("usize")); code += part
        code += local_get(length) + right_length + OP["i64.eq"]
        code += OP["if"] + VALTYPE["i32"]
        code += left_data + right_data + local_get(length) + call(self.backend.bytes_equality())
        code += OP["else"] + const(0, "i32") + OP["end"]
        return code

    def equal_values(self, left, right, node):
        left_type, right_type = left.attrs["resolved"], right.attrs["resolved"]
        code = self.compared_operand(left, False)
        if left_type.name == "error" and right_type != left_type:
            code += self.expression_as(right, left_type)
            right_type = left_type
        else:
            code += self.compared_operand(right, True)
        return code + call(self.backend.equality(left_type, right_type, node))

    def ires_finish(self, publish, failed, site, pending_first=False):
        # Cleanup runs before the globals are written: a deferred call may
        # use them for its own results.
        edge = "typed-error propagation" if pending_first else "return"
        return self.emit_unwind(0, pending_first, site=site, edge=edge) + self.epilogue() + publish + failed + OP["return"]

    def ires_return(self, n):
        ty = self.fn.attrs["return"]
        if not n.children:
            return self.ires_finish(b"", const(0, "i32"), n)
        node = n.children[0]
        if node.attrs["resolved"] == ty.elem:
            code = self.expr(node)
            if ty.elem == VOID:
                return code + self.ires_finish(b"", const(0, "i32"), n)
            code, value = self.capture(code, ty.elem)
            publish = local_get(value) + global_set(self.backend.result_globals[value_type(ty.elem)])
            return code + self.ires_finish(publish, const(0, "i32"), n)
        if node.kind == "call":
            name, args = self.backend.ir.call_parts(node)
            if name == "fail":
                code, data = self.error_code(node)
                code, tag = self.capture(code, Ty("u32"))
                return code + self.ires_finish(self.publish_data(data), local_get(tag), n)
            if (ty.elem == VOID and node.attrs["resolved"] == ty and not node.attrs.get("indirect")
                    and name in self.backend.internal_results):
                # The flag of the callee is the flag of this function: no result is built to read it from.
                code, failed = self.capture(self.raw_result(node), Ty("i32"))
                part, data = self.returned_data() if self.carries_data(ty) else (b"", None)
                return code + part + self.ires_finish(self.publish_data(data), local_get(failed), n)
        layout = self.layout(ty)
        code, result = self.capture(self.expression_as(node, ty), Ty("u32"))
        part, failed = self.capture(local_get(result) + load(Ty("i32"), layout.offset("failed")), Ty("i32"))
        code += part
        publish = b""
        if ty.elem != VOID:
            part, value = self.capture(self.read(add_offset(local_get(result), layout.offset("value")), ty.elem), ty.elem)
            code += part
            publish = local_get(value) + global_set(self.backend.result_globals[value_type(ty.elem)])
        if self.carries_data(ty):
            part, data = self.capture(wasm_error_data.load_word(self.backend, ty.size, local_get(result), layout), Ty("u64"))
            code += part
            publish = (local_get(failed) + OP["if"] + BLOCK_VOID + self.publish_data(data)
                       + (OP["else"] + publish if publish else b"") + OP["end"])
        return code + self.ires_finish(publish, local_get(failed), n)

    def internal_result(self, n, code, ty):
        """Finish a call to an internal-result function: code left the flag."""
        if self.raw_call is n:
            self.raw_call = None
            return code
        result, layout = self.slot(ty), self.layout(ty)
        code, failed = self.capture(code, Ty("i32"))
        code += self.zero(result, ty, stores=True) + local_get(failed) + OP["if"] + BLOCK_VOID
        code += result + local_get(failed) + store(Ty("i32"), layout.offset("failed"))
        if self.carries_data(ty):
            code += wasm_error_data.store_word(self.backend, ty.size, result, layout, global_get(self.backend.result_globals["i64"]))
        if ty.elem != VOID:
            code += OP["else"] + self.write(add_offset(result, layout.offset("value")),
                                            global_get(self.backend.result_globals[value_type(ty.elem)]), ty.elem)
        return code + OP["end"] + result

    def epilogue(self):
        # Size is patched after all expression slots have been reserved.
        # Use a dedicated local holding the original incoming pointer instead.
        return (self.flush_params(self.param_caches) + local_get(self.saved_sp)
                + global_set(self.backend.stack_global) + self.backend.location_mark(self.fn, "release"))

    def flush_params(self, caches):
        return b"".join(local_get(self.param_caches[cache][0]) + local_get(cache) + store(self.param_caches[cache][1])
                        for cache in caches)

    def generate(self):
        self.saved_sp = self.local(Ty("u32"))
        body = None
        if self.backend.experimental_v128 or self.backend.experimental_float_v128:
            body = packed_simd_body(self)
        if body is None:
            body = super().block(self.fn.children)
            if "destroys" in self.fn.attrs:
                value = self.fn.attrs["params"][0]
                body += self.destroy(self.env[value.value], value.attrs["type"], disarm=True, contents=True)
        else:
            body += self.epilogue() + OP["return"]
        body += self.emit_unwind(0)
        self.cleanup.pop()
        if self.fn.attrs["return"] == VOID:
            body += self.epilogue()
        else:
            body += OP["unreachable"]
        if self.elide_frame and not self.frame_used:
            # Line marks are no code: the frame is judged without them, and
            # they stay only where the lean code is the same with them.
            marked_body = self.setup + body
            plain = self.backend.without_line_marks(marked_body)
            lean = without_frame(plain, self.saved_sp, self.frame, self.backend.stack_global)
            if lean is not None:
                self.frameless = True
                if plain is not marked_body:
                    marked = without_frame(marked_body, self.saved_sp, self.frame, self.backend.stack_global)
                    if marked is not None and self.backend.without_line_marks(marked) == lean:
                        return marked
                return lean
        # The stack pointer is only ALIGNMENT-aligned: a stricter slot takes the
        # frame base down to its alignment, inside room reserved for that.
        size = align(max(self.frame_size, 1), ALIGNMENT) + self.frame_alignment - ALIGNMENT
        if size >= 1 << 32:
            self.backend.fail(self.fn, "aligned function frame exceeds wasm32 address space")
        if self.backend.worker_stacks is not None:
            if self.frame_alignment > ALIGNMENT:
                self.backend.fail(self.fn, "over-aligned worker frame")
            # The normal epilogue restores the same instance-local pointer.
            frame = self.frame if self.frame_used else None
            return self.backend.worker_stacks.enter(size, self.saved_sp, frame=frame) + self.setup + body
        prologue = global_get(self.backend.stack_global) + local_tee(self.saved_sp)
        # Release reports R011 too, but names no source (SPEC.md, "Trap reports").
        overflow = self.backend.trap(self.fn if self.backend.trap_reports else None, "R011", "Stack overflow")
        if size <= STACK_TOP - STACK_BOTTOM:
            # Every writer of the stack pointer keeps it in
            # [STACK_BOTTOM, STACK_TOP]: entries reset it to STACK_TOP, a frame
            # is only taken after this guard, and epilogues restore the value
            # read here. So one comparison against a constant that cannot wrap
            # decides the overflow trap.
            prologue += trap_if(const(STACK_BOTTOM + size, "i32") + OP["i32.lt_u"], overflow)
        else:
            prologue += trap_if(const(STACK_BOTTOM, "i32") + OP["i32.lt_u"], overflow)
            prologue += trap_if(local_get(self.saved_sp) + const(STACK_BOTTOM, "i32")
                                + OP["i32.sub"] + const(size, "i32") + OP["i32.lt_u"], overflow)
        prologue += local_get(self.saved_sp) + const(size, "i32") + OP["i32.sub"]
        if self.frame_alignment > ALIGNMENT:
            prologue += const(-self.frame_alignment, "i32") + OP["i32.and"]
        if self.frame_used:
            # An unused frame only bounds recursion, so nothing reads its base.
            prologue += local_tee(self.frame)
        return (prologue + global_set(self.backend.stack_global) + self.backend.location_mark(self.fn, "allocate")
                + self.setup + body)

    def held_in_locals(self, n, ty):
        """Whether a let of an internal-result call keeps its result in locals.

        Every read of the binding must be try name or try move name, so no
        reader needs the result's memory layout."""
        source = n.children[0]
        if (ty.name != "error" or is_aggregate(ty.elem) or self.owns(ty) or n.attrs.get("mutable")
                or source.kind != "call" or self.backend.ir.call_parts(source)[0] not in self.backend.internal_results):
            return False
        if "try_only" not in self.__dict__:
            self.try_only = try_only_bindings(self.fn)
        return n.attrs.get("binding") in self.try_only

    def hold_result(self, n, ty):
        code, failed = self.capture(self.raw_result(n.children[0]), Ty("i32"))
        value = None
        if ty.elem != VOID:
            part, value = self.capture(global_get(self.backend.result_globals[value_type(ty.elem)]), ty.elem)
            code += part
        data = None
        if self.carries_data(ty):
            part, data = self.returned_data()
            code += part
        self.env[n.value] = HeldResult(failed, value, data)
        return code

    def raw_result(self, source):
        """Call an internal-result function: its error code stays on the stack, its value in the result global."""
        # An argument may hold another try, which takes its own raw call.
        outer, self.raw_call = self.raw_call, source
        code = self.invoke(source)
        if self.raw_call is source:
            self.backend.fail(source, "internal result call was not lowered")
        self.raw_call = outer
        return code

    def held_probe(self, n):
        """The held result h of (h catch A) != (h catch B) with distinct integer or bool literals A and B, or None."""
        sides = n.children
        if not all(s.kind == "binary" and s.value == "catch" and s.children[0].kind == "name"
                   and s.children[1].kind == "literal" for s in sides):
            return None
        names = {s.children[0].value for s in sides}
        held = self.env.get(sides[0].children[0].value)
        values = [s.children[1].value for s in sides]
        if (len(names) != 1 or not isinstance(held, HeldResult) or values[0] == values[1]
                or not all(type(v) in {int, bool} for v in values) or sides[0].attrs["resolved"].name in {"f32", "f64"}):
            return None
        return held

    def take_held(self, n, ty):
        """(code, address) binding the success of a catch |e| where it lies, or None.

        error_handlers.py holds the caught result in a hidden binding and takes
        its value once, after the failure has left the block. So the payload's
        owner can replace the result's, with nothing copied or cleared."""
        if not (n.kind == "enum_take" and n.attrs["tag"] == "value" and n.attrs["resolved"] == ty and self.owns(ty)
                and n.children[0].kind == "name" and n.children[0].value.startswith("@catch_")):
            return None
        source = n.children[0]
        held, source_type = self.env[source.value], source.attrs["resolved"]
        owners = self.cleanup.current.owners
        index = next((i for i, owner in enumerate(owners) if owner.value == held and owner.ty == source_type), None)
        if index is None or owners[index].forgotten:
            return None
        del owners[index]
        self.taken_held.add(source.attrs["binding"])
        code, payload = self.capture(add_offset(held, enum_payload(self.layout(source_type), "value")), Ty("u32"))
        return code, local_get(payload)

    def adopt_temporary(self, n, ty):
        """(code, address) binding a fresh owned value where it lies, or None.

        A call result, a try on one, or an aggregate literal lands in a frame
        slot that only this expression uses; slots are never reused, so the
        binding can own it instead of a copy, and the temporary's owner (with
        the zeroing its release needed) goes away."""
        if not self.owns(ty) or n.attrs["resolved"] != ty:
            return None
        if not (n.kind in {"call", "record", "array"}
                or (n.kind == "prefix" and n.value == "try" and n.children[0].kind == "call")):
            return None
        scope = self.cleanup.current
        mark = scope.mark()
        code = self.expr(n)
        value = scope.owners[mark].value if len(scope.owners) == mark + 1 else None
        if (scope is self.cleanup.current and value is not None and scope.owners[mark].temporary
                and scope.owners[mark].ty == ty and len(value) == 2 and value[0] == LOCAL_GET):
            del scope.owners[mark]
            self.adopted_where_it_lies = True
            # expr tees the address; the binding keeps that local.
            return code + OP["drop"], value
        self.adopted_where_it_lies = False
        # Not a lone temporary: copy it into a slot of its own, as transfer does.
        address = self.slot(ty)
        code, original = self.tee(address + code, ty)
        return code + self.store_value(ty) + self.clear(local_get(original), ty, n), address

    def capture(self, code, ty):
        index = self.local(ty)
        return code + local_set(index), index

    def reuse(self, code, ty):
        """capture(), except that a bare local read is used where it lies.

        Only for a value read within the expression being emitted, or for an
        address: no expression writes a local that already exists, and a local
        holding an address is a parameter or a capture, written at one site."""
        if len(code) == 2 and code[0] == LOCAL_GET:
            return b"", code[1]
        return self.capture(code, ty)

    def tee(self, code, ty):
        """Capture a value its first reader consumes straight from the stack."""
        index = self.local(ty)
        return code + local_tee(index), index

    def owns(self, ty):
        return self.backend.destruction.plan(ty).owns

    def clear(self, address, ty, source=None, *, tracked=False):
        """Zero a moved-from owner; source is the IR node whose value moved.

        It stays tracked where another match arm leaves its payload (enum_lowering)."""
        if not self.owns(ty):
            return b""
        if not tracked: self.forget_moved(address, ty, source)
        # A moved-from place is not read again before it is rewritten whole,
        # except by its scope's destroy: clear only the words that destroy
        # reads when they are known without a tag.
        disarmed = self.disarm_stores(address, ty) if zero_stores(address, 0) is not None else None
        return self.zero(address, ty) if disarmed is None else disarmed

    def forget_moved(self, address, ty, source=None):
        """Stop tracking a moved-from Cleanup owner: zeroing its bytes, which
        disarms every other owner, would still run its Cleanup body.

        It is forgotten by identity: a named owner by its binding's address, a
        temporary by the node that produced it. Every move out of an owner
        must come through here, whichever way it clears the bytes."""
        if not self.backend.destruction.calls_drop(ty):
            return
        if source is not None and source.kind == "prefix" and source.value == "move":
            self.cleanup.forget(identity=source)
            source = source.children[0]
        if source is not None and source.kind == "name" and source.value in self.env:
            self.cleanup.forget(self.env[source.value])
        self.cleanup.forget(address, identity=source)

    def disarm_stores(self, address, ty):
        """Stores clearing the owned pointers and lengths destroy reads, or None."""
        code = b""
        for action in self.backend.destruction.plan(ty).actions:
            if isinstance(action, ReleaseArena):
                code += address + const(0, "i64") + store(Ty("u64"))
            elif isinstance(action, ReleaseBuffer):
                layout = self.layout(ty)
                code += address + const(0, "i32") + store(Ty("u32"), layout.offset("data"))
                code += address + const(0, "i64") + store(Ty("usize"), layout.offset("len"))
            elif isinstance(action, DestroyField):
                part = self.disarm_stores(add_offset(address, self.layout(ty).offset("f_" + action.name)), action.plan.ty)
                if part is None:
                    return None
                code += part
            elif not isinstance(action, ForEachBuffer):
                return None
        return code

    def release_temporaries(self, mark):
        # A released temporary's slot is never read again: no zeroing.
        return b"".join(self.destroy(owner.value, owner.ty, dead=True)
                        for owner in self.cleanup.current.release_temporaries(mark))

    def block(self, body):
        self.cleanup.push()
        # An address that a branch computes is unknown to the next one and after both.
        addresses = self.element_addresses
        code = super().block(body)
        # A block ending in return/break/continue unwound on that exit; a
        # block-end unwind after it could never execute.
        if not body or body[-1].kind not in {"return", "break", "continue"}:
            code += self.emit_unwind(len(self.cleanup) - 1)
        self.element_addresses = addresses
        self.cleanup.pop()
        return code

    def loop_condition(self, node):
        mark = self.cleanup.current.mark()
        code = self.expr(node)
        code += self.release_temporaries(mark)
        # The body starts right after the condition held; facts stay until a
        # statement may write the index (see statement).
        if self.pending_loop_facts is not None and self.pending_loop_facts[0] is node:
            # A new set: statement() keeps the one saved before the loop, so
            # an in-place union would leak these facts past it.
            self.proven = self.proven | self.pending_loop_facts[1]
            self.pending_loop_facts = None
        return code

    def emit_unwind(self, depth, pending_first=False, *, site=None, edge="scope exit"):
        if self.backend.audit_ir:
            from crank_lang.ir.exit_verify import exit_actions
            actions = exit_actions(self.cleanup, depth, pending_first, self.fn, site, edge, target="direct-wasm")
        else:
            actions = self.cleanup.unwind(depth, pending_first)
        code = b""
        for item in actions:
            if isinstance(item, Deferred):
                previous = self.env, self.capabilities
                self.env, self.capabilities = item.environment, item.capabilities
                mark = self.cleanup.current.mark()
                code += self.expr(item.expression)
                code += self.release_temporaries(mark)
                self.env, self.capabilities = previous
            else:
                # Unwinding leaves the owner's scope, so its storage is dead.
                self.failing = edge == "typed-error propagation"
                code += self.destroy(item.value, item.ty, dead=True)
                self.failing = False
        return code

    def destroy(self, address, ty, dead=False, disarm=False, contents=False, plan=None):
        """Release what `address` owns, and leave there what the caller asks for.

        disarm: a later destroy of the same place finds nothing to free (the
        drop after a last use, whose scope destroys the owner again). dead:
        the storage is not read again (a scope's owners when it exits, a
        released temporary). Neither: the owned words are zero, but the
        elements of a fixed array are as they were, so the caller rewrites,
        clears or forgets the place. A call of the type's function always
        disarms (destruction_functions.py), which satisfies all three."""
        plan, code = plan or self.backend.destruction.plan(ty), b""
        if plan.called(self.failing) and not contents:
            self.backend.destruction_calls.setdefault(self.fn.value, set()).add(plan.function)
            return address + call(self.backend.functions[plan.function])
        for action in plan.actions:
            if isinstance(action, ReleaseArena):
                code += address + load(Ty("u64")) + call(self.backend.allocator.arena_destroy)
                if disarm:
                    code += address + const(0, "i64") + store(Ty("u64"))
                elif not dead:
                    code += self.zero(address, ty)
            elif isinstance(action, ReleaseBuffer):
                # Moved-out and empty buffers hold null data; testing it here
                # skips a call that release would return from at once.
                data = self.scratch_address(0)
                code += self.data(address, ty) + local_tee(data) + OP["if"] + BLOCK_VOID
                code += self.block_of(local_get(data), self.heap_alignment(ty)) + call(self.backend.allocator.release) + OP["end"]
                if disarm:
                    # A later destroy reads only the data pointer and, for
                    # owned elements, the length.
                    code += address + const(0, "i32") + store(Ty("u32"), self.layout(ty).offset("data"))
                    code += address + const(0, "i64") + store(Ty("usize"), self.layout(ty).offset("len"))
                elif not dead:
                    code += self.zero(address, ty)
            elif isinstance(action, DestroyField):
                field = add_offset(address, self.layout(ty).offset("f_" + action.name))
                code += self.destroy(field, action.plan.ty, dead, disarm)
            elif isinstance(action, OnSuccess):
                code += address + load(Ty("u32"), self.layout(ty).offset("failed")) + OP["i32.eqz"]
                code += OP["if"] + BLOCK_VOID
                code += self.destroy(add_offset(address, self.layout(ty).offset("value")), action.payload.ty, dead, disarm)
                code += OP["end"]
            elif isinstance(action, OnVariant):
                code += address + load(Ty("u32")) + const(action.tag, "i32") + OP["i32.eq"]
                code += OP["if"] + BLOCK_VOID
                offset = self.layout(ty).offset("payload", "v_" + str(action.tag))
                code += self.destroy(add_offset(address, offset), action.payload.ty, dead, disarm) + OP["end"]
            elif isinstance(action, ClearTag):
                code += address + const(0, "i32") + store(Ty("u32"))
            elif isinstance(action, CallDrop):
                code += address + call(self.backend.functions[action.function])
            elif isinstance(action, (ForEach, ForEachBuffer)):
                index = self.local(Ty("usize"))
                code += const(0, "i64") + local_set(index)
                code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
                count = self.length(address, ty) if isinstance(action, ForEachBuffer) else const(action.count, "i64")
                code += local_get(index) + count + OP["i64.ge_u"] + OP["br_if"] + uleb(1)
                # The elements die with the buffer released after this loop.
                # A disarmed fixed array is destroyed again at scope exit, so
                # its elements are disarmed too; a buffer's elements are not
                # visited again once its length is cleared.
                inline = disarm and isinstance(action, ForEach)
                code += self.destroy(self.element(address, ty, local_get(index)), action.element.ty, not inline, inline)
                code += local_get(index) + const(1, "i64") + OP["i64.add"] + local_set(index)
                code += OP["br"] + uleb(0) + OP["end"] + OP["end"]
        return code

    def base_place(self, n):
        return self.place(n) if n.kind in {"name", "member", "index", "deref", "static_table"} else self.expr(n)

    def name_storage(self, name):
        if name == "context":
            return self.capabilities[-1][1]
        return self.env[name]

    def one_of(self, base, ty, tags):
        """The test that the enum whose address is in local base holds one of these variants."""
        code = b""
        for index, tag in enumerate(tags):
            code += local_get(base) + tag_is(self.backend.ir.records, ty, tag) + (OP["i32.or"] if index else b"")
        return code

    def variant_offset(self, enum, tag, field):
        """Where a field of a variant, or for None its whole payload, lies in the enum."""
        offset = self.layout(enum).offset("payload", f"v_{tag}")
        if field is None: return offset
        return offset + self.layout(self.backend.ir.records[enum.name].children[tag - 1].attrs["type"]).offset("f_" + field)

    def variant_place(self, n):
        """The address of what an arm of several variants reads: base + offset, chosen by the tag if the offsets differ."""
        enum, layouts = n.children[0].attrs["resolved"], n.attrs["layouts"]
        code, base = self.capture(self.base_place(n.children[0]), enum)
        if not self.tag_known(n):
            code += trap_if(self.one_of(base, enum, [tag for tag, _ in layouts]) + OP["i32.eqz"], self.payload_trap(n))
        offsets = {}
        for tag, field in layouts: offsets.setdefault(self.variant_offset(enum, tag, field), []).append(tag)
        # The offset of the most variants needs no test.
        (last, _), *others = sorted(offsets.items(), key=lambda held: (-len(held[1]), held[0]))
        if not others: return code + add_offset(local_get(base), last)
        code += local_get(base)
        for offset, _ in others: code += const(offset, "i32")
        code += const(last, "i32")
        for _, tags in reversed(others): code += self.one_of(base, enum, tags) + OP["select"]
        return code + OP["i32.add"]

    def take_shared(self, n):
        """Bind what every variant of an arm gives up, end the owners that its pattern drops, and empty the enum."""
        take = n.children[0]
        source = take.children[0]
        enum, layouts = source.attrs["resolved"], take.attrs["layouts"]
        code, base = self.capture(self.base_place(source), enum)
        if not self.tag_known(take):
            code += trap_if(self.one_of(base, enum, [tag for tag, *_ in layouts]) + OP["i32.eqz"], self.payload_trap(take))
        bound = [(b, self.slot(b.attrs["resolved"]), b.attrs["resolved"]) for b in n.attrs["bindings"]]
        groups = {}
        for tag, _, fields, dropped in layouts:
            key = (tuple(self.variant_offset(enum, tag, field) for field in fields),
                   tuple((self.variant_offset(enum, tag, field), ty) for field, ty, _ in dropped if self.owns(ty)))
            groups.setdefault(key, []).append(tag)
        for index, ((offsets, dropped), tags) in enumerate(groups.items()):
            if index < len(groups) - 1: code += self.one_of(base, enum, tags) + OP["if"] + BLOCK_VOID
            for (_, slot, ty), offset in zip(bound, offsets):
                field = add_offset(local_get(base), offset)
                code += self.write(slot, field if is_aggregate(ty) else field + self.backend.load(ty), ty)
            for offset, ty in dropped: code += self.destroy(add_offset(local_get(base), offset), ty)
            if index < len(groups) - 1: code += OP["else"]
        code += OP["end"] * (len(groups) - 1)
        if n.attrs["owning"]: code += self.clear(local_get(base), enum, source, tracked=take.attrs.get("payload_left", False))
        for b, slot, ty in bound:
            self.env[b.value] = slot
            if self.owns(ty):
                self.cleanup.current.add_owner(slot, ty)
                self.bindings[b.attrs["binding"]] = slot
        return code

    def tag_known(self, n):
        """Whether the match arm around a payload access already proved its tag.

        The arm's own enum_is test proves it. The last arm has only the failed
        tests of the other arms, which decide a niche enum because its word has
        two states (SPEC "Niche enum layout").
        """
        if type(n.attrs["tag"]) is str: return True  # placed by catch |e| after its test
        known = n.attrs.get("tag_known")
        if known == "rest":
            return bool(niche_tag(self.backend.ir.records[n.children[0].attrs["resolved"].name]))
        return known == "tested"

    def place(self, n):
        if n.kind == "deref":
            return self.expr(n.children[0])
        if n.kind == "static_table":
            # Read-only data segment; the checker rejects writes through it.
            return const(self.backend.intern_table(n.attrs["static_table"], n), "i32")
        if n.kind == "name":
            address = self.name_storage(n.value)
            if isinstance(address, int):
                if address in self.param_caches:
                    return local_get(self.param_caches[address][0])
                self.backend.fail(n, "expected addressable storage for a scalar local")
            return address
        if n.kind == "member":
            source = n.children[0]
            offset = self.layout(source.attrs["resolved"]).offset("f_" + n.value)
            return add_offset(self.base_place(source), offset)
        if n.kind == "enum_borrow":
            source = n.children[0]
            source_type = source.attrs["resolved"]
            tag = n.attrs["tag"]
            if "layouts" in n.attrs: return self.variant_place(n)
            if self.tag_known(n):
                return add_offset(self.place(source), self.layout(source_type).offset("payload", f"v_{tag}"))
            code, base = self.tee(self.place(source), source_type)
            address = local_get(base)
            if "tags" in n.attrs: code += OP["drop"] + trap_if(self.one_of(base, source_type, n.attrs["tags"]) + OP["i32.eqz"], self.payload_trap(n))
            else: code += trap_if(tag_is(self.backend.ir.records, source_type, tag) + OP["i32.eqz"], self.payload_trap(n))
            offset = self.layout(source_type).offset("payload", f"v_{tag}")
            return code + add_offset(address, offset)
        if n.kind == "index":
            source, index = n.children
            source_type = source.attrs["resolved"]
            fields = self.cached_descriptor(source, source_type)
            if self.backend.audit_ir:
                from . import index_audit
                index_audit.descriptor(self, source, fields)
            if n.attrs.get("proof") == "slab-brand":
                # A slab never reallocates. Clearing, moving or replacing it
                # invalidates all its Ids (SPEC "Proven check elision"), so a
                # branded use can reuse the push address even across calls.
                id_cast = index.kind == "cast" and index.attrs.get("id_index")
                if id_cast and source.kind == "name" and index.children[0].kind == "name":
                    key = (source.attrs.get("binding"), index.children[0].attrs.get("binding"))
                    if key in self.slab_addresses:
                        return local_get(self.slab_addresses[key])
                # The brand proof gives id < len (SPEC "Proven check elision").
                data = local_get(fields[0]) if fields is not None else self.data(self.base_place(source), source_type)
                stride = self.layout(source_type.elem).size
                if not id_cast:
                    return data + indexed_offset(self.index_value(index), stride) + OP["i32.add"]
                # An id is one u32 word: widening it to usize only to wrap it again is the identity.
                scale = const(stride, "i32") + OP["i32.mul"] if stride != 1 else b""
                return data + self.expr(index.children[0]) + scale + OP["i32.add"]
            audit = self.backend.audit_ir
            if fields is not None:
                proven = None
                if source_type.name == "slice":
                    proven = index_audit.proven(self, source, index) if audit else self.proven_index(source, index)
                if proven is not None:
                    result = self.cached_element(fields, source_type, proven)
                    if audit:
                        index_audit.address(self, n, None, proven, result, fields)
                    if index.kind != "literal":
                        return result
                    folded = self.fold_literal_element(fields, source_type, proven, result)
                    if audit and folded != result:
                        index_audit.literal_address(self, n, fields, proven, folded)
                    return folded
                raw = self.index_value(index)
                code, idx = self.tee(raw, Ty("i64"))
                code += trap_if(local_get(fields[1]) + OP["i64.ge_u"], self.index_trap(n))
                if audit:
                    index_audit.retained(self, n, raw, idx, code, fields=fields)
                if source_type.name == "slice" and id(n) in self.__dict__.get("sure_indexes", ()):
                    # The check passed and the statement cannot write the
                    # index, so later reads need no second check.
                    fact = (source.attrs["binding"], index.attrs["binding"], 0)
                    self.proven = self.proven | {fact}
                    self.learned.add(fact)
                result = self.cached_element(fields, source_type, local_get(idx))
                if audit:
                    index_audit.address(self, n, None, local_get(idx), result, fields)
                return code + result
            if source_type.name == "array":
                proven = (index_audit.proven(self, source, index, source_type.size) if audit
                          else self.proven_array_index(index, source_type.size))
                if proven is not None:
                    cached = self.element_addresses.get(self.element_key(source, index))
                    if cached is not None:
                        return local_get(cached)
                    base = self.base_place(source)
                    result = self.element(base, source_type, proven)
                    if audit:
                        index_audit.address(self, n, base, proven, result)
                    return result
            code, base = self.reuse(self.base_place(source), source_type)
            raw = self.index_value(index)
            evaluated, idx = self.tee(raw, Ty("i64"))
            length = self.length(local_get(base), source_type)
            # A length never reaches 2**63, so the unsigned comparison also
            # rejects every negative index. The teed index is its left operand.
            evaluated += trap_if(length + OP["i64.ge_u"], self.index_trap(n))
            result = self.element(local_get(base), source_type, local_get(idx))
            if audit:
                index_audit.retained(self, n, raw, idx, evaluated, base=local_get(base))
                index_audit.address(self, n, local_get(base), local_get(idx), result)
            return code + evaluated + result
        self.backend.fail(n, "expression has no addressable storage")

    def snapshot_descriptor(self, ty, address):
        """Read a descriptor from a repeatable address into two scalar locals."""
        pointer, data = self.capture(self.data(address, ty), Ty("u32"))
        size, length = self.capture(self.length(address, ty), Ty("usize"))
        return pointer + size, (data, length)

    def cache_slice(self, binding, ty, address):
        code, slots = self.snapshot_descriptor(ty, address)
        fields = self.buffer_fields if ty.name == "buffer" else self.slice_fields
        fields[binding.attrs["binding"]] = slots
        return code

    def slice_setup(self, binding, ty, address):
        code = self.cache_slice(binding, ty, address)
        if self.backend.audit_ir:
            from . import index_audit
            index_audit.cache(self, binding, address, code)
        return code

    def view_fields(self, source):
        """Reuse only existing slice locals, never a borrowed buffer descriptor."""
        if source.kind != "name" or source.attrs.get("binding") not in self.stable_views:
            return None
        fields = self.cached_slice(source)
        if self.backend.audit_ir:
            from . import index_audit
            index_audit.descriptor(self, source, fields)
        return fields

    def find_byte(self, args):
        source = args[0]
        ty = source.attrs["resolved"]
        if source.kind == "member" and source.children[0].kind == "name" and ty.name == "slice":
            # A splitter stores its input view in a record. Snapshot both
            # fields before the separator or start can change that record,
            # without copying the descriptor into a temporary stack frame.
            setup, fields = self.snapshot_descriptor(ty, self.place(source))
            return setup + super().find_byte(args, fields=fields)
        return super().find_byte(args, fields=self.view_fields(source))

    def search_match(self, binding, source):
        """Keep a hot, by-value search match in locals through tag and payload reads."""
        if (not self.loop_depths or self.backend.trap_reports or self.backend.line_table
                or self.backend.no_trap or self.owns(binding.attrs["resolved"])):
            return None
        match = matched_byte_search(self.backend.ir, source)
        if match is None:
            return None
        args, split = match
        if split:
            # Do not duplicate the word loop across several static sites.
            name = source.attrs["callee"]
            if binding.attrs.get("field_pattern") or sum(
                    use.attrs.get("callee") == name for use in self.call_uses) != 1:
                return None
            layout = self.layout(args[0].attrs["resolved"])
            if layout.offset("data") != 0 or layout.offset("len") != 8 or layout.size != 16:
                return None
            # Snapshot the named input before either arm runs. The separator
            # and zero offset are literals, so no argument can rebind it.
            code, (base, size) = self.snapshot_descriptor(args[0].attrs["resolved"], self.place(args[0]))
        else:
            view = self.byte_view(args[0])
            if view is None:
                return None
            code, data, length = view
            pointer, base = self.reuse(data, Ty("u32"))
            count, size = self.reuse(length, Ty("usize"))
            code += pointer + count
        scan = super().find_byte(args, fields=(base, size))
        part, position = self.capture(scan, Ty("usize"))
        self.env[binding.value] = position
        self.search_views[binding.attrs["binding"]] = size, base if split else None
        return code + part

    def bind_split_pair(self, binding, source, base, size):
        """Only a successful Some binding needs the two ordinary slice descriptors."""
        ty = binding.attrs["resolved"]
        pair = self.slot(ty)
        self.env[binding.value] = pair
        layout = self.layout(ty)
        position = local_get(self.name_storage(source.value))
        # The arm implies position < size. Adding one cannot wrap, and
        # position + 1 == size is a valid empty right-hand slice.
        code, first = self.capture(position + const(1, "i64") + OP["i64.add"], Ty("usize"))
        right = local_get(base) + local_get(first) + OP["i32.wrap_i64"] + OP["i32.add"]
        remaining = local_get(size) + local_get(first) + OP["i64.sub"]
        for field, pointer, count in (("left", local_get(base), position), ("right", right, remaining)):
            offset = layout.offset("f_" + field)
            # Store the wasm32 pointer and its padding in one word.
            code += pair + pointer + OP["i64.extend_i32_u"] + memory_op("i64.store", offset=offset)
            code += pair + count + memory_op("i64.store", offset=offset + 8)
        return code

    def cached_descriptor(self, node, ty):
        if ty.name == "buffer" and node.kind == "name":
            return self.buffer_fields.get(node.attrs.get("binding"))
        return self.cached_slice(node)

    def cached_slice(self, node):
        return self.slice_fields.get(node.attrs.get("binding")) if node.kind == "name" else None

    def cached_element(self, fields, ty, index64):
        return (local_get(fields[0]) + indexed_offset(index64, self.layout(ty.elem).size)
                + OP["i32.add"])

    def fold_literal_element(self, fields, ty, proven, code):
        """code, the cached_element() of a proven index, with a literal index scaled.

        fold_offsets() then moves the offset into the load or store. The proof
        puts the element inside the slice, so data + offset cannot wrap. The
        result is shorter than code. DWARF builds match initializer bytes
        before and after folding, so they keep the original form.
        """
        if self.backend.dwarf_slots is not None:
            return code
        offset = literal_offset(proven, self.layout(ty.elem).size)
        return code if offset is None else add_offset(local_get(fields[0]), offset)

    def readonly_address(self, node, target):
        source = node.attrs['resolved']
        synthetic_length = (node.kind == "member" and node.value == "len"
                            and node.children[0].attrs["resolved"].name in {"array", "buffer", "slice", "str"})
        if source == target and not synthetic_length and node.kind in {"name", "member", "index", "enum_borrow", "deref"}:
            return self.place(node)
        if self.owns(source) or self.owns(target):
            self.backend.fail(node, "readonly owner arguments require stable storage")
        value = self.borrow(node, target) if target.name == "slice" else self.adapt(self.expr(node), source, target)
        snapshot = self.slot(target)
        return self.write(snapshot, value, target) + snapshot

    def index_value(self, n):
        ty = n.attrs["resolved"]
        code = self.expr(n)
        if SCALARS[ty.name] == "i32":
            code += OP["i64.extend_i32_s" if ty.name.startswith("i") else "i64.extend_i32_u"]
        return code

    def length(self, address, ty):
        if ty.name == "array":
            return const(ty.size, "i64")
        return address + load(Ty("usize"), self.layout(ty).offset("len"))

    def data(self, address, ty):
        if ty.name == "array":
            return address
        return address + memory_op("i32.load", offset=self.layout(ty).offset("data"))

    def element(self, address, ty, index64):
        return (self.data(address, ty) + indexed_offset(index64, self.layout(ty.elem).size)
                + OP["i32.add"])

    def guarded_suffix_start(self, n):
        """For s[i + 1..s.len], a live i < s.len proves both checks.

        Restrict the end to this exact captured length. A separate end may
        be smaller or have effects, and i <= s.len cannot justify the step.
        """
        source, start, stop = n.children
        if not n.attrs.get("base_first") and not (
                stop.kind == "member" and stop.value == "len" and stop.children[0].kind == "name"
                and stop.children[0].attrs.get("binding") == source.attrs["binding"]):
            return None
        if start.kind != "binary" or start.value != "+" or start.attrs["resolved"] != Ty("usize"):
            return None
        index, step = start.children
        if (index.kind != "name" or index.attrs["resolved"] != Ty("usize")
                or step.kind != "literal" or step.value != 1 or step.attrs["resolved"] != Ty("usize")):
            return None
        raw = self.audited_view_index(source, index)
        return None if raw is None else raw + const(1, "i64") + OP["i64.add"]

    def audited_view_index(self, source, index):
        if self.backend.audit_ir:
            from . import index_audit
            return index_audit.proven(self, source, index)
        return self.proven_index(source, index)

    def guarded_word_load(self, n, name, args):
        """Read a whole word under a live bound on its last byte.

        Recognize the specialized bytes.read_le wrapper before late inlining
        loses the relation between the caller's index and slice length.
        """
        from crank_lang.frontend.frontend import core_module_path
        ir = self.backend.ir
        ty = n.attrs["resolved"]
        if (self.backend.line_table or self.backend.trap_reports or self.backend.no_trap
                or ty.name not in INTEGER_TYPES):
            return None
        if name == "load_little_endian":
            if (name in ir.functions or len(args) != 3 or args[0].attrs["resolved"] != Ty("slice", Ty("u8"))
                    or args[2].attrs["resolved"] != Ty("usize")):
                return None
            return self.proven_word_read(args[0], args[2], ty)
        fn = ir.functions.get(name)
        if (not self.backend.inline_calls or not fn or not fn.attrs.get("core_module")
                or core_module_path(fn.token) != "bytes" or fn.attrs.get("using")
                or len(args) != 2 or len(fn.children) != 1):
            return None
        params = fn.attrs["params"]
        types = [Ty("slice", Ty("u8")), Ty("usize")]
        if ([a.attrs["resolved"] for a in args] != types or [p.attrs["type"] for p in params] != types
                or any(p.attrs["mutable"] or p.attrs.get("readonly") for p in params)):
            return None
        ret = fn.children[0]
        if ret.kind != "return" or len(ret.children) != 1 or ret.children[0].kind != "call":
            return None
        call = ret.children[0]
        builtin, operands = ir.call_parts(call)
        if (builtin != "load_little_endian" or builtin in ir.functions or len(operands) != 3
                or call.attrs["resolved"] != ty or operands[1].value != ty.name
                or any(arg.kind != "name" or arg.attrs.get("binding") != param.attrs["binding"]
                       for arg, param in zip(operands[::2], params))):
            return None
        return self.proven_word_read(args[0], args[1], ty)

    def proven_word_read(self, source, index, ty):
        """Share the last-byte proof for the intrinsic and its checked wrapper."""
        from crank_lang.frontend.frontend import Node
        from crank_lang.ir.bounds_facts import offset_name
        fields = self.view_fields(source)
        parsed = offset_name(index)
        if fields is None or parsed is None:
            return None
        base, offset, _ = parsed
        if base.kind != "name" or base.attrs["resolved"] != Ty("usize") or offset >= 1 << 32:
            return None
        # Probe the final byte with the same validator used by element
        # access. The synthetic expression is never evaluated. If it fits,
        # the caller's smaller checked addition cannot overflow either.
        row = INTEGER_TYPES[ty.name]
        last = offset + row.bits // 8 - 1
        step = Node("literal", index.token, last, attrs={"resolved": Ty("usize")})
        end = Node("binary", index.token, "+", [base, step], {"resolved": Ty("usize")})
        view = source.attrs["binding"]
        proof = view_index_proven(self.proven, view, end)
        if proof is None:
            return None
        if self.backend.audit_ir:
            bounds_audit.element(self.fn.value, end, view, self.proven, proof, target="direct-wasm")
        raw = self.audited_view_index(source, base)
        if raw is None:
            return None
        return (local_get(fields[0]) + raw + OP["i32.wrap_i64"] + OP["i32.add"]
                + memory_op(row.wasm_load, offset=offset))

    def guarded_search_start(self, n):
        """For s[i..bytes_find(s, byte, i)], the hit or sentinel is in [i, len].

        A search past the end returns len, so the lower bound needs a live
        proof. Keep both reads of i identical by admitting only a simple
        separator operand. The caller has already checked view stability.
        """
        source, start, stop = n.children
        if (start.kind != "name" or start.attrs["resolved"] != Ty("usize")
                or stop.kind != "call" or n.attrs.get("base_first")):
            return None
        ir = self.backend.ir
        name, args = ir.call_parts(stop)
        if name != "bytes_find" or name in ir.functions or len(args) != 3:
            return None
        data, byte, at = args
        if (data.kind != "name" or data.attrs.get("binding") != source.attrs["binding"]
                or byte.kind not in {"name", "literal"} or at.kind != "name"
                or start.attrs.get("binding") is None or at.attrs.get("binding") != start.attrs["binding"]):
            return None
        return self.audited_view_index(source, start)

    def subslice(self, n, into=None):
        """Check the range once and materialize its descriptor at a fresh address.

        Only the result and initialization paths can supply a destination.
        Assignment still snapshots both fields before modifying an old place.
        Keep the captured base even when a bound expression rebinds its source.
        """
        ty = n.attrs["resolved"]
        source, start, stop = n.children
        source_type = Ty("slice", source.attrs["resolved"].elem)
        fields = self.view_fields(source)
        if fields is None:
            code, base = self.capture(self.borrow(source), source_type)
            length = self.length(local_get(base), source_type)
        else:
            code, length = b"", local_get(fields[1])
        prefix = start.kind == "literal" and start.value == 0
        proved_start = None
        if fields is not None and self.proven and not prefix:
            proved_start = (self.guarded_search_start(n) if stop.kind == "call"
                            else self.guarded_suffix_start(n))
        if not prefix:
            first_value = proved_start if proved_start is not None else self.index_value(start)
            part, first = self.capture(first_value, Ty("i64"))
            code += part
        end = length if n.attrs.get("base_first") else self.index_value(stop)
        part, last = self.capture(end, Ty("i64"))
        code += part
        # A zero start is at most every unsigned end. A cached length read
        # from the same Wasm local cannot be above itself.
        check_end = fields is None or end != length
        if proved_start is None and (not prefix or check_end):
            failed = self.range_trap(n)
            if not prefix:
                code += trap_if(local_get(last) + local_get(first) + OP["i64.lt_u"], failed)
            if check_end:
                code += trap_if(local_get(last) + length + OP["i64.gt_u"], failed)
        if prefix:
            data = local_get(fields[0]) if fields is not None else self.data(local_get(base), source_type)
            count = local_get(last)
        else:
            data = (self.cached_element(fields, source_type, local_get(first)) if fields is not None
                    else self.element(local_get(base), source_type, local_get(first)))
            count = local_get(last) + local_get(first) + OP["i64.sub"]
        result = self.slot(ty) if into is None else into
        layout = self.layout(ty)
        if into is not None and layout.offset("len") == 8:
            # Write the wasm32 pointer and its padding as one word.
            code += result + data + OP["i64.extend_i32_u"] + memory_op("i64.store")
        else:
            code += result + data + memory_op("i32.store")
        code += result + count + store(Ty("usize"), layout.offset("len"))
        return code + result if into is None else code

    def borrow(self, n, target=None):
        source = n.attrs["resolved"]
        element = Ty("u8") if source.name == "str" else source.elem
        if target is not None and element != target.elem:
            self.backend.fail(n, "view adaptation cannot change the backing element representation")
        if source.name == "slice":
            return self.expr(n)
        if source.name not in {"array", "buffer", "str"}:
            self.backend.fail(n, "only array/buffer/slice/str storage can be borrowed")
        # A str shares the data/len descriptor fields; its bytes are not copied.
        target = Ty("slice", element)
        result = self.slot(target)
        # The result address is a frame constant, so it can precede the place.
        code = result + self.base_place(n)
        if source.name != "array":
            # An array is its own data and has a constant length; a buffer's
            # descriptor is read twice.
            code, address = self.tee(code, source)
            code += self.data(b"", source)
        code += memory_op("i32.store", offset=self.layout(target).offset("data"))
        length = self.length(b"" if source.name == "array" else local_get(address), source)
        code += result + length + store(Ty("usize"), self.layout(target).offset("len"))
        return code + result

    def raw_pointer(self, n):
        """Lower base:ptr operations to linear-memory access (docs/design/unsafe-model-design.md 10).

        A pointer is a usize word holding a wasm32 address. ptr.of takes the
        frame slot of an address-taken local (address_taken_bindings) or the
        data address of an array or slice. Accesses check null only, like
        emitted C; ptr.write evaluates the pointer, the value, then the check.
        Returns None for nodes that keep their ordinary lowering.
        """
        attrs = n.attrs
        wrap = OP["i32.wrap_i64"]
        if n.kind == "cast" and "raw_source" in attrs:
            place = n.children[0]
            if attrs["raw_aggregate"]:
                ty = place.attrs["resolved"]
                base = self.base_place(place)
                address = base if ty.name == "array" else self.data(base, ty)
            else:
                address = self.place(place)
            return address + OP["i64.extend_i32_u"]
        if "raw_read" in attrs and n.kind in {"cast", "binary"}:
            ty = BOOL if n.kind == "binary" else attrs["resolved"]
            at = self.local(Ty("usize"))
            code = self.expr(n.children[0].children[1]) + local_set(at)
            code += trap_if(local_get(at) + OP["i64.eqz"], self.null_trap(n))
            return code + self.read(local_get(at) + wrap, ty)
        if n.kind == "call" and "raw_write" in attrs:
            evaluated, checked = n.children[1].children
            value_node = evaluated.children[0]
            if "raw_value" in value_node.attrs: value_node = value_node.children[0]
            ty = value_node.attrs["resolved"]
            at, value = self.local(Ty("usize")), self.local(ty)
            code = self.expr(checked.children[0].children[1]) + local_set(at)
            code += self.expr(value_node) + local_set(value)
            code += trap_if(local_get(at) + OP["i64.eqz"], self.null_trap(n))
            return code + self.write(local_get(at) + wrap, local_get(value), ty)
        if n.kind == "cast" and attrs.get("raw_offset"):
            address_node, moved = n.children[0].children
            count_node = moved.children[1].children[1].children[0]
            at, count = self.local(Ty("usize")), self.local(Ty("i64"))
            # The count first, then the address, as on the interpreter and C.
            code = self.index_value(count_node) + local_set(count)
            code += self.expr(address_node) + local_set(at)
            code += trap_if(local_get(at) + OP["i64.eqz"] + local_get(count) + const(0, "i64")
                            + OP["i64.ne"] + OP["i32.and"],
                            self.backend.trap(n, "R031", "Pointer offset is outside its allocation"))
            return (code + local_get(at) + local_get(count) + const(attrs["raw_offset"], "i64")
                    + OP["i64.mul"] + OP["i64.add"])
        return None

    def expr(self, n):
        if n.kind in {"cast", "binary", "call"} and n.attrs.keys() & RAW_POINTER_ATTRS:
            raw = self.raw_pointer(n)
            if raw is not None: return raw
        if n.kind == "binary" and n.value == "and":
            left, right = n.children
            lhs = self.expr(left)
            self.labels.append(None)
            saved = self.proven
            self.proven = saved | {fact for fact in bound_facts(left, self.slice_fields, self.bound_aliases)
                                           | transitive_facts(left, saved)
                                   if not fact_written(fact, right, may_write)}
            if self.backend.audit_ir:
                from crank_lang.backends.direct_wasm import guard_audit
                guard_audit.edge(self, left, True, self.proven - saved, prior=saved, right=right)
            # Its temporaries exist only when the left was true, so they end here.
            self.cleanup.push()
            rhs = self.expr(right) + self.emit_unwind(len(self.cleanup) - 1)
            self.cleanup.pop()
            self.proven = saved
            self.labels.pop()
            return self.boolean_branch(n, lhs, rhs)
        if n.kind == "binary" and n.value == "or":
            # The right side runs only after the left was false, so index
            # checks the left always runs have passed and its comparisons failed.
            left, right = n.children
            lhs = self.expr(left)
            self.labels.append(None)
            saved = self.proven
            self.proven = (saved | refuted_indexes(left, n, self.slice_fields)
                           | {fact for fact in bound_facts(left, self.slice_fields, self.bound_aliases, holds=False)
                              if not fact_written(fact, right, may_write)})
            if self.backend.audit_ir:
                from crank_lang.backends.direct_wasm import guard_audit
                guard_audit.edge(self, left, False, self.proven - saved, right=right)
            self.cleanup.push()
            rhs = self.expr(right) + self.emit_unwind(len(self.cleanup) - 1)
            self.cleanup.pop()
            self.proven = saved
            self.labels.pop()
            return self.boolean_branch(n, lhs, rhs)
        ty = n.attrs["resolved"]
        owner = self.owns(ty)
        if owner and n.kind in {"name", "member", "index", "deref"}:
            return self.place(n)
        code = self.emit_expr(n)
        if owner:
            code, result = self.tee(code, ty)
            self.cleanup.current.add_owner(local_get(result), ty, temporary=True, identity=n)
        return code

    def moved_place(self, n):
        """The place of `move name` for an owned aggregate, or None.

        A consumer that copies the value out and then clears its source can
        read the binding itself: nothing runs between the copy and the clear,
        so the snapshot that move otherwise takes is redundant."""
        if not (n.kind == "prefix" and n.value == "move" and n.children[0].kind == "name"):
            return None
        ty = n.attrs["resolved"]
        if not (is_aggregate(ty) and self.owns(ty)):
            return None
        return self.place(n.children[0])

    def transfer(self, destination, n, target):
        source = n.attrs["resolved"]
        if not self.owns(target):
            return self.write(destination, self.expression_as(n, target), target)
        moved = self.moved_place(n)
        if source == target:
            code, original = self.tee(destination + (self.expr(n) if moved is None else moved), source)
            return code + self.store_value(target) + self.clear(local_get(original), source, n)
        code, original = self.capture(self.expr(n) if moved is None else moved, source)
        address = local_get(original)
        return code + self.write(destination, self.adapt(address, source, target), target) + self.clear(address, source, n)

    def zero_gaps(self, address, ty, written):
        """Clear the bytes of `ty` at `address` that no (offset, size) range in
        `written` covers: with stores per gap, or the whole value at once."""
        size, cursor, gaps = self.layout(ty).size, 0, []
        for offset, length in sorted(written):
            if offset > cursor:
                gaps.append((cursor, offset - cursor))
            cursor = max(cursor, offset + length)
        if cursor < size:
            gaps.append((cursor, size - cursor))
        code = b""
        for offset, gap in gaps:
            part = zero_stores(add_offset(address, offset), gap)
            if part is None:
                return self.zero(address, ty, stores=True)
            code += part
        return code

    def can_fill_array(self, n, ty):
        """Small repeat initializers arrive expanded, just like explicit lists.
        Only coalesce exact integer literals with a uniform byte pattern.
        Expressions (including traps) still run once per written element."""
        if n.attrs.get("filled"):
            return True
        # At three stores even eight-byte elements save work after charging fill bytes.
        if len(n.children) < 3 or ty.elem.name not in INTEGER_TYPES:
            return False
        first = n.children[0]
        if first.kind != "literal" or (first.value != 0 and self.layout(ty.elem).size != 1):
            return False
        return all(item.kind == "literal" and item.attrs["resolved"] == ty.elem and item.value == first.value
                   for item in n.children)

    def fill_array(self, destination, n, ty):
        """Store the common value in every element at `destination`."""
        value, size, done = n.children[0], self.layout(ty).size, self.layout(ty.elem).size
        source = value.attrs["resolved"]
        if source != ty.elem:
            # The value is adapted once, in the first element; the copies below take it from there.
            code, slot = self.capture(self.expr(value), source)
            code += self.write(destination, self.adapt(local_get(slot), source, ty.elem), ty.elem)
        elif value.kind == "literal" and not value.value and ty.elem != Ty("str"): return self.zero(destination, ty)
        elif done == 1 and not is_aggregate(ty.elem):
            return destination + self.expr(value) + const(size, "i32") + memory_fill()
        else: code = self.write(destination, self.expr(value), ty.elem)
        while done < size:  # each copy doubles the part that is filled
            part = min(done, size - done)
            code += add_offset(destination, done) + destination + const(part, "i32") + memory_copy()
            done += part
        return code

    def record_snapshot(self, destination, ty, fields, targets, *, leave_address=True):
        """Evaluate every field before writing the unowned, unadapted record.

        Only coalesce all-zero scalars into whole words when the word
        stores alone cost no more than the field stores. Clearing a gap
        such as the three bytes after an i32 and bool takes two stores,
        whereas bulk expansion can clear the entire slot in one.
        """
        layout = self.layout(ty)
        padded = sum(self.layout(target).size for target in targets) != layout.size
        compact = (padded and layout.size <= INLINE_ZERO_BYTES and layout.size % 8 == 0
                   and layout.size // 8 <= len(targets))
        code = b""
        for (name, operand), target in zip(fields.items(), targets, strict=True):
            offset = layout.offset("f_" + name)
            value = self.expr(operand)
            compact = compact and value in ZERO_CONSTANTS and not is_aggregate(target)
            code += add_offset(destination, offset) + value
        result = destination if leave_address else b""
        if compact:
            return self.zero(destination, ty, stores=True) + result
        if padded:
            code += self.zero(destination, ty)
        return code + b"".join(self.store_value(target) for target in reversed(targets)) + result

    def replacement_fields(self, fn):
        """A small integer leaf result that can overlap the last parameter.

        Both ends of the call use the same test. The callee stacks every
        field before any store, including fields that still read the old
        record. No cleanup or later computation can observe a partial write.
        """
        params = fn.attrs["params"]
        ty = fn.attrs["return"]
        if (self.backend.line_table or not params or not fn.children or fn.attrs.get("using")
                or params[-1].attrs["type"] != ty or params[-1].attrs["mutable"]
                or params[-1].attrs.get("readonly")):
            return None
        last = fn.children[-1]
        if (last.kind != "return" or len(last.children) != 1
                or any(stmt.kind != "bind" for stmt in fn.children[:-1])):
            return None
        value = last.children[0]
        if (value.kind != "record" or value.attrs["resolved"] != ty
                or not 1 <= len(value.attrs["fields"]) <= 4
                or any(field.attrs["type"].name not in INTEGER_TYPES
                       for field in self.backend.ir.records[ty.name].children)):
            return None
        fields = self.scalar_record_fields(value)
        if fields and record_reader_body(fn, self.backend.ir, only_return=last):
            return [target for _, _, target in fields]
        return None

    def replace_private_record(self, lhs, rhs, ty):
        """Use the old record as the result slot of an eligible direct call."""
        name, args = self.backend.ir.call_parts(rhs)
        fn = self.backend.ir.functions.get(name)
        if (fn is None or not args or args[-1].attrs.get("binding") != lhs.attrs["binding"]
                or not reads_private_record(fn, args, self.private_records, self.backend.ir)
                or self.replacement_fields(fn) is None):
            return None
        return self.call_into(self.place(lhs), rhs, ty)

    def build_into(self, destination, n, ty):
        """Code writing literal `n` at `destination` field by field, or None.

        Only for a destination that nothing else in this function reads, such
        as the caller's result slot: each field is written as its operand is
        evaluated, in source order, so the literal needs no frame slot and no
        whole-value copy. Operands that need adaptation or own resources keep
        the general path, as do niche-tagged enums."""
        k = n.kind
        if k not in {"array", "record", "variant"} or n.attrs["resolved"] != ty or self.owns(ty):
            return None
        if k == "array" and self.can_fill_array(n, ty): return self.fill_array(destination, n, ty)
        layout = self.layout(ty)
        written = []
        code = b""
        if k == "variant":
            record = self.backend.ir.records[ty.name]
            if niche_tag(record):
                return None
            operands = n.children
            targets = [record.children[n.attrs["tag"] - 1].attrs["type"]] if operands else []
            offsets = [layout.offset("payload", "v_" + str(n.attrs["tag"]))] if operands else []
            tag = n.attrs["tag"]
            if offsets == [8] and layout.offset("tag") == 0:
                # The low word holds the tag. Clear its alignment gap with
                # the same little-endian store, leaving the payload untouched.
                code = destination + const(tag, "i64") + memory_op("i64.store")
                written.append((0, 8))
            else:
                code = self.store_tag(destination, ty, tag)
                written.append((layout.offset("tag"), self.layout(Ty("u32")).size))
        elif k == "record":
            operands = list(n.attrs["fields"].values())
            fields = {f.value: f.attrs["type"] for f in self.backend.ir.records[ty.name].children}
            targets = [fields[name] for name in n.attrs["fields"]]
            offsets = [layout.offset("f_" + name) for name in n.attrs["fields"]]
        else:
            operands = n.children
            targets = [ty.elem] * len(operands)
            offsets = [i * self.layout(ty.elem).size for i in range(len(operands))]
        if any(operand.attrs["resolved"] != target or self.owns(target)
               for operand, target in zip(operands, targets)):
            return None
        for operand, target, offset in zip(operands, targets, offsets):
            code += self.write_into(add_offset(destination, offset), operand, target)
            written.append((offset, self.layout(target).size))
        return self.zero_gaps(destination, ty, written) + code

    def initialize_binding(self, address, init, ty):
        """A fresh binding is unreachable while its initializer runs."""
        if ty.name == "slice" and init.kind != "slice":
            # A direct call returning this exact descriptor can write it here.
            # Adapting an array or buffer must still borrow the original place.
            built = self.call_into(address, init, ty)
            if built is not None:
                return built
        elif not self.owns(ty) and init.attrs.get("resolved") == ty:
            return self.write_into(address, init, ty)
        return self.transfer(address, init, ty)

    def call_into(self, destination, n, ty):
        """Code calling `n` with `destination` as its result slot, or None."""
        if (n.kind != "call" or n.attrs.get("indirect") or n.attrs["resolved"] != ty
                or not is_aggregate(ty) or self.owns(ty)):
            return None
        name, _ = self.backend.ir.call_parts(n)
        if (name not in self.backend.functions or name not in self.backend.ir.functions
                or name in self.backend.internal_results or name in IO_INTRINSICS):
            return None
        return self.invoke(n, into=destination)

    def write_into(self, destination, n, ty):
        """Write the value of `n` at a destination nothing else reads.

        Literals are built in place, calls return into it, and a named
        aggregate is copied from its storage without a snapshot: nothing runs
        between reading the source and writing the destination."""
        if is_aggregate(ty) and n.attrs["resolved"] == ty and not self.owns(ty):
            if n.kind == "slice" and ty.name == "slice":
                return self.subslice(n, destination)
            built = self.build_into(destination, n, ty)
            if built is None:
                built = self.call_into(destination, n, ty)
            if built is not None:
                return built
            if n.kind == "name":
                storage = self.name_storage(n.value)
                if not isinstance(storage, int):
                    return self.write(destination, storage, ty)
            if n.kind == "enum_borrow": return self.write(destination, self.place(n), ty)
            if n.kind == "enum_take":
                # The payload is copied from the scrutinee without a snapshot;
                # an unowned payload leaves nothing in the source to clear.
                source = n.children[0]
                source_type = source.attrs["resolved"]
                code, base = self.capture(self.base_place(source), source_type)
                if not self.tag_known(n):
                    test = self.one_of(base, source_type, n.attrs.get("tags", (n.attrs["tag"],)))
                    code += trap_if(test + OP["i32.eqz"], self.payload_trap(n))
                if n.attrs["tag"] == "error" and self.carries_data(source_type):
                    return code + self.caught_error(destination, base, source_type)
                offset = enum_payload(self.layout(source_type), n.attrs["tag"])
                if n.attrs["tag"] == "error":
                    return code + self.write(destination, add_offset(local_get(base), offset), ty)
                return code + self.write(destination, add_offset(local_get(base), offset), ty) + self.clear(local_get(base), source_type, *([source] if n.attrs["tag"] == "value" else []))
        return self.write(destination, self.expr(n), ty)

    def caught_error(self, destination, base, ty):
        """Build at destination the error enum value of the failed result at the address in local base."""
        code, data = self.capture(wasm_error_data.load_word(self.backend, ty.size, local_get(base), self.layout(ty)), Ty("u64"))
        part, tag = self.capture(local_get(base) + load(Ty("u32"), self.layout(ty).offset("failed")), Ty("u32"))
        return (code + part + self.zero(destination, ty.size, stores=True)
                + wasm_error_data.unpack(self.backend, ty.size, destination, local_get(tag), local_get(data)))

    def return_aggregate(self, node, ty):
        destination = local_get(0)
        if node.kind == "record":
            targets = self.replacement_fields(self.fn)
            if targets is not None:
                return self.record_snapshot(destination, ty, node.attrs["fields"], targets, leave_address=False)
        if ty.name == "slice" and node.kind == "call" and node.attrs["resolved"] == ty:
            name, args = self.backend.ir.call_parts(node)
            if name == "view" and args[0].attrs["resolved"].name in {"array", "buffer"}:
                source = args[0]
                source_ty = source.attrs["resolved"]
                # Evaluate the backing place once, then capture both fields
                # before writing the caller's result (which may overlap it).
                # Both fields are read onto the Wasm stack before either is
                # written.
                code, address = self.reuse(self.base_place(source), source_ty)
                layout = self.layout(ty)
                code += destination + self.data(local_get(address), source_ty)
                code += destination + self.length(local_get(address), source_ty)
                return code + store(Ty("usize"), layout.offset("len")) + store(Ty("u32"), layout.offset("data"))
        if ty.name == "error" and not is_aggregate(ty.elem):
            if node.attrs["resolved"] == ty.elem:
                return self.write_success(destination, ty, self.expr(node))
            if node.kind == "call":
                name, args = self.backend.ir.call_parts(node)
                if name == "fail":
                    code, data = self.error_code(node)
                    return self.write_code(destination, ty, code, data)
        if ty.name == "error" and is_aggregate(ty.elem) and node.attrs["resolved"] == ty.elem:
            # Success with an aggregate value: write the value field of the
            # caller's slot directly instead of building a whole result to copy.
            offset = self.layout(ty).offset("value")
            value = add_offset(destination, offset)
            clear = self.zero_around(destination, ty, offset, self.layout(ty.elem).size)
            moved = self.moved_place(node)
            if moved is not None:
                # Nothing runs between reading the binding and clearing it.
                code, original = self.capture(moved, Ty("u32"))
                code += clear + self.write(value, local_get(original), ty.elem)
                self.forget_moved(local_get(original), ty.elem, node)
                return code + self.zero(local_get(original), ty.elem, stores=True)
            if not self.owns(ty.elem):
                return clear + self.write_into(value, node, ty.elem)
        if (ty.name != "slice" or node.kind == "slice") and node.attrs["resolved"] == ty and not self.owns(ty):
            # The caller's fresh result slot is not reachable from this frame.
            return self.write_into(destination, node, ty)
        if node.kind == "call" and node.attrs["resolved"] == ty and not node.attrs.get("indirect"):
            if self.backend.ir.call_parts(node)[0] in READ_ALL_INTRINSICS:
                # The read builds its result where it is told to, so nothing is copied or cleared.
                from crank_lang.backends.direct_wasm.direct_wasm_io import emit_io
                return emit_io(self, node, into=destination) + OP["drop"]
        return self.transfer(destination, node, ty)

    def simd_v128(self, node, shape, operands):
        """Keep vectors on the operand stack only, with the same snapshot ABI."""
        operation = node.value
        lane = shape.elem.name
        lanes_per_chunk = vector_block_lanes(shape.elem)
        if lane in INTEGER_TYPES:
            integer = INTEGER_TYPES[lane]
            splat, extract, replace, ne = V128_INTEGER_LANES[integer.bits]
            if integer.bits < 32 and not integer.signed:
                extract += 1  # extract_lane_u immediately follows extract_lane_s
        else:
            splat, extract, replace, ne = V128_FLOAT_LANES[lane]
        chunks = shape.size // lanes_per_chunk
        first = local_get(operands[0])
        if operation in {"extract", "replace"}:
            chunk, index = divmod(node.attrs["lane"], lanes_per_chunk)
        if operation == "extract":
            return first + v128_at(V128_LOAD, 16 * chunk) + v128_op(extract) + bytes([index])
        if operation in {"equal", "not_equal"}:
            # Merge the per-lane mismatch masks before testing for any bit.
            code = b""
            for i in range(chunks):
                read = v128_at(V128_LOAD, 16 * i)
                code += first + read + local_get(operands[1]) + read + v128_op(ne)
                if i:
                    code += v128_op(0x50)  # v128.or
            return code + v128_op(0x53) + (OP["i32.eqz"] if operation == "equal" else b"")

        result = self.slot(node.attrs["resolved"])
        if operation == "wrapping_add":
            code = v128_wrapping_add(INTEGER_TYPES[lane].bits, result, first, local_get(operands[1]), chunks)
        else:
            values = []
            for i in range(chunks):
                if operation == "splat":
                    value = first + v128_op(splat)
                elif operation in {"from_array", "to_array", "replace"}:
                    value = first + v128_at(V128_LOAD_ARRAY if operation == "from_array" else V128_LOAD, 16 * i)
                    if operation == "replace" and i == chunk:
                        value += local_get(operands[1]) + v128_op(replace) + bytes([index])
                else:
                    self.backend.fail(node, f"unsupported SIMD operation {operation}")
                values.append(value)
            code = v128_result(result, values, V128_STORE_ARRAY if operation == "to_array" else V128_STORE)
        return code + result

    def simd(self, node):
        """SIMD operations over the ordinary aggregate storage and calling convention."""
        shape = node.attrs["simd_shape"]
        lane_type, count = shape.elem, shape.size
        stride = self.layout(lane_type).size
        result_type = node.attrs["resolved"]
        operation = node.value
        carrier = value_type(lane_type)
        code, operands = self.eager_slots(node.children)
        packed = ((self.backend.experimental_v128 and lane_type.name in INTEGER_TYPES)
                  or (self.backend.experimental_float_v128 and lane_type.name in {"f32", "f64"}))
        if packed and count * stride in (16, 32):
            self.backend.module.uses_simd128 = True
            return code + self.simd_v128(node, shape, operands)
        if operation == "extract":
            return code + local_get(operands[0]) + load(lane_type, node.attrs["lane"] * stride)
        if operation in {"equal", "not_equal"}:
            left, right = map(local_get, operands)
            for lane in range(count):
                offset = lane * stride
                code += left + load(lane_type, offset) + right + load(lane_type, offset) + OP[f"{carrier}.eq"]
                if lane:
                    code += OP["i32.and"]
            if operation == "not_equal":
                code += OP["i32.eqz"]
            return code

        result = self.slot(result_type)
        if operation in {"from_array", "to_array", "replace"}:
            code += self.write(result, local_get(operands[0]), result_type)
            if operation == "replace":
                code += result + local_get(operands[1]) + store(lane_type, node.attrs["lane"] * stride)
        elif operation == "splat":
            for lane in range(count):
                code += result + local_get(operands[0]) + store(lane_type, lane * stride)
        elif operation == "wrapping_add":
            left, right = map(local_get, operands)
            for lane in range(count):
                offset = lane * stride
                # Narrow stores truncate the sum modulo the lane width.
                code += (result + left + load(lane_type, offset) + right + load(lane_type, offset)
                         + OP[f"{carrier}.add"] + store(lane_type, offset))
        else:
            self.backend.fail(node, f"unsupported SIMD operation {operation}")
        return code + result

    def guarded_addition(self, n):
        """Apply the checked cursor step proof to a value such as end = at + 4."""
        if (not self.proven or self.backend.line_table or self.backend.trap_reports
                or self.backend.no_trap):
            return None
        base, delta = n.children
        if (base.kind != "name" or base.attrs.get("binding") in self.fact_blockers
                or delta.kind != "literal"):
            return None
        # The same live bound proves both at += k and at + k. Only use
        # the assignment for validation. Neither operand can change at.
        from crank_lang.frontend.frontend import Node
        step = Node("assign", n.token, "+=", [base, delta])
        if not exact_step(step, self.proven):
            return None
        if self.backend.audit_ir:
            from crank_lang.ir import loop_verify
            loop_verify.increment(self.fn.value, step, self.proven)
        return self.expr(base) + self.expr(delta) + OP["i64.add"]

    def emit_expr(self, n):
        ty, k = n.attrs["resolved"], n.kind
        if k == "binary" and n.value == "+" and ty == Ty("usize"):
            result = self.guarded_addition(n)
            if result is not None:
                return result
        if k == "simd":
            return self.simd(n)
        if k == "deref":
            return self.read(self.place(n),ty)
        if k == "prefix" and n.value == "ref":
            return self.place(n.children[0])
        if k == "literal" and ty.name == "str":
            pointer, length = self.backend.intern_string(n.value, n)
            result = self.slot(ty)
            code = self.zero(result, ty)
            code += result + const(pointer, "i32") + memory_op("i32.store", offset=self.layout(ty).offset("data"))
            code += result + const(length, "i64") + store(Ty("usize"), self.layout(ty).offset("len"))
            return code + result
        if k == "prefix" and n.value == "try":
            source = n.children[0]
            source_type = source.attrs["resolved"]
            target = self.fn.attrs["return"]
            # A try of a test reports its error first, so it takes the general path.
            reported = len(n.children) > 1
            if source.kind == "call" and target.name == "error" and not reported and not is_aggregate(ty):
                name, args = self.backend.ir.call_parts(source)
                if name == "slab_push" and self.scalar_record_fields(args[1]) is not None:
                    # The full slab propagates straight from the push, so no
                    # result is built for the id to be read back from.
                    return self.push_buffer(source, args[0].children[0], args[1], full="slab full",
                                            error_code=n.attrs["error_code"], failure_site=n)
            if (source.kind == "call" and target.name == "error" and not reported
                    and self.backend.ir.call_parts(source)[0] in INT_CHECKED_INTRINSICS):
                # The overflow flag branches straight to the propagated failure; no result is built.
                name, args = self.backend.ir.call_parts(source)
                code, value, overflow = self.checked_arithmetic(name, args, ty)
                code += overflow + OP["if"] + BLOCK_VOID
                code += self.return_code(const(n.attrs["error_code"], "i32"), n)
                return code + OP["end"] + local_get(value)
            if self.backend.fuse_try_push and not reported and ty == VOID and source.kind == "call" and target.name == "error":
                name, args = self.backend.ir.call_parts(source)
                if name == "buffer.push":
                    return self.push_buffer(source, args[0].children[0], args[1],
                                            error_code=n.attrs["error_code"], failure_site=n)
            held = source.children[0] if source.kind == "prefix" and source.value == "move" else source
            held = self.env.get(held.value) if held.kind == "name" else None
            held = held if isinstance(held, HeldResult) else None
            if held or source.kind == "call" and self.backend.ir.call_parts(source)[0] in self.backend.internal_results:
                # The flag is the error code.
                code, flag = (b"", held.code) if held else self.capture(self.raw_result(source), Ty("i32"))
                code += local_get(flag) + OP["if"] + BLOCK_VOID
                if reported: code += self.report_failure(n, local_get(flag))
                data = held.data if held else None
                if not held and self.carries_data(source_type):
                    part, data = self.returned_data()
                    code += part
                if self.ires:
                    code += self.emit_unwind(0, pending_first=True, site=n, edge="typed-error propagation") + self.epilogue() + self.publish_data(data) + self.included_code(n, local_get(flag)) + OP["return"]
                else: code += self.return_code(self.included_code(n, local_get(flag)), n, data)
                return code + OP["end"] + (b"" if ty == VOID else local_get(held.value) if held
                                           else global_get(self.backend.result_globals[value_type(ty)]))
            if (ty == VOID and source.kind == "call"
                    and self.backend.ir.call_parts(source)[0] == "buffer.push"):
                # This try reads the status, and the error only after a
                # failure, so the push may leave the rest of a success unset.
                self.status_only_push = source
            scope = self.cleanup.current
            mark = scope.mark()
            storage = self.name_storage(source.value) if source.kind == "name" else None
            if (storage is not None and not isinstance(storage, int) and not self.owns(source_type)
                    and source.attrs.get("binding") in self.immutable_bindings()):
                # Nothing writes an immutable binding: test it where it lies.
                code, original = self.tee(storage, source_type)
            else:
                code, original = self.tee(self.expr(source), source_type)
            # A call's result slot is this expression's own temporary: its
            # payload can be the value itself, with no snapshot to copy and no
            # result to zero, once its owner moves from the result to the
            # payload (expr registers the payload when the try returns it).
            adopted = (source.kind == "call" and is_aggregate(ty) and len(scope.owners) == mark + 1
                       and scope.owners[mark].temporary and scope.owners[mark].ty == source_type)
            code += load(Ty("i32"), self.layout(source_type).offset("failed"))
            code += OP["if"] + BLOCK_VOID
            failed = local_get(original) + load(Ty("u32"), self.layout(source_type).offset("failed"))
            if reported: code += self.report_failure(n, failed)
            data = None
            if self.carries_data(source_type):
                part, data = self.capture(wasm_error_data.load_word(self.backend, source_type.size, local_get(original), self.layout(source_type)), Ty("u64"))
                code += part
            code += self.return_code(self.included_code(n, failed), n, data) + OP["end"]
            payload = add_offset(local_get(original), self.layout(source_type).offset("value"))
            if adopted and scope is self.cleanup.current and len(scope.owners) == mark + 1:
                del scope.owners[mark]
                return code + payload
            return code + self.read(payload, ty) + self.clear(local_get(original), source_type, source)
        if k == "binary" and n.value == "!=" and self.held_probe(n) is not None:
            # (h catch A) != (h catch B) with distinct literals A and B: whether h failed.
            held = self.held_probe(n)
            code = local_get(held.code) + const(0, "i32") + OP["i32.ne"]
            if self.backend.audit_ir:
                from crank_lang.backends.direct_wasm import body_verify
                body_verify.wasm_held_catch(self.fn.value, n, code, held)
            return code
        if k == "binary" and n.value == "catch" and n.children[0].kind == "name" and isinstance(self.env.get(n.children[0].value), HeldResult):
            held = self.env[n.children[0].value]
            fallback = self.expr(n.children[1])
            code = (local_get(held.code) + OP["if"] + VALTYPE[value_type(ty)] + fallback
                    + OP["else"] + local_get(held.value) + OP["end"])
            if self.backend.audit_ir:
                from crank_lang.backends.direct_wasm import body_verify
                body_verify.wasm_held_catch(self.fn.value, n, code, held, fallback)
            return code
        if k == "binary" and n.value == "catch":
            left, right = n.children
            source_type = left.attrs["resolved"]
            source = self.expr(left)
            code, original = self.tee(source, source_type)
            code += load(Ty("i32"), self.layout(source_type).offset("failed"))
            code += OP["if"] + BLOCK_VOID
            self.cleanup.push()
            result = None if ty == VOID else self.slot(ty)
            fallback = self.expr(right) if result is None else self.transfer(result, right, ty)
            unwind = self.emit_unwind(len(self.cleanup) - 1, site=n, edge="catch fallback")
            if self.backend.audit_ir and not unwind:
                from crank_lang.ir import sequence_verify
                sequence_verify.empty_catch_cleanup(self.fn.value, n, self.cleanup.current)
            code += fallback + unwind
            self.cleanup.pop()
            success = None
            if result is not None:
                payload = add_offset(local_get(original), self.layout(source_type).offset("value"))
                value = payload if is_aggregate(ty) else payload + load(ty)
                success = self.write(result, value, ty)
                code += OP["else"] + success
            clear = self.clear(local_get(original), source_type, left)
            code += OP["end"] + clear
            if self.backend.audit_ir:
                from crank_lang.backends.direct_wasm import body_verify
                body_verify.wasm_catch(self.fn.value, n, code, source, original, self.layout(source_type).offset("failed"),
                                       fallback, unwind, success, clear, self.owns(source_type))
            if result is None:
                return code
            return code + (result if is_aggregate(ty) else result + load(ty))
        if k == "binary" and n.value in {"and", "or"}:
            left, right = n.children
            lhs = self.expr(left)
            self.cleanup.push()
            rhs = self.expr(right) + self.emit_unwind(len(self.cleanup) - 1)
            self.cleanup.pop()
            return self.boolean_branch(n, lhs, rhs)
        if k == "static_table":
            return self.read(self.place(n), ty)
        if k == "name":
            storage = self.name_storage(n.value)
            if isinstance(storage, int):
                return local_get(storage)
            if n.attrs.get("binding") in self.stable_views:
                # The descriptor is fixed for the binding's scope, so its storage
                # already is a valid snapshot; consumers only read or copy it.
                return storage
            return self.read(storage, ty)
        if k == "array" and self.can_fill_array(n, ty):
            destination = self.slot(ty)
            return self.fill_array(destination, n, ty) + destination
        if k in {"array", "record", "variant"}:
            operands = list(n.attrs["fields"].values()) if k == "record" else n.children
            if k == "array":
                targets = [ty.elem] * len(operands)
            elif k == "record":
                fields = {f.value: f.attrs["type"] for f in self.backend.ir.records[ty.name].children}
                targets = [fields[name] for name in n.attrs["fields"]]
            else:
                targets = [self.backend.ir.records[ty.name].children[n.attrs["tag"] - 1].attrs["type"]] if operands else []
            if all(operand.attrs["resolved"] == target and not self.owns(target)
                   for operand, target in zip(operands, targets)):
                # Nothing is adapted or cleared, so each value waits on the
                # Wasm stack above the address of its field. Operands still
                # run in source order before the destination is zeroed; the
                # stores then unwind the stack, and fields do not overlap.
                destination = self.slot(ty)
                if k == "record":
                    return self.record_snapshot(destination, ty, n.attrs["fields"], targets)
                layout, code = self.layout(ty), b""
                for i, operand in enumerate(operands):
                    if k == "array":
                        offset = i * self.layout(ty.elem).size
                    else:
                        offset = layout.offset("payload", "v_" + str(n.attrs["tag"]))
                    code += add_offset(destination, offset) + self.expr(operand)
                code += self.zero(destination, ty)
                if k == "variant":
                    code += self.store_tag(destination, ty, n.attrs["tag"])
                code += b"".join([self.store_value(target) for target in reversed(targets)])
                return code + destination
            code, slots = b"", []
            for operand in operands:
                # A moved Cleanup value is a pending operand from here on: a later
                # operand that fails destroys it before the remaining locals.
                pending = operand is not operands[-1] and self.backend.destruction.calls_drop(operand.attrs["resolved"])
                moved = None if pending else self.moved_place(operand)
                if moved is not None:
                    # The moved binding holds the value until its field is
                    # written below, which clears it: no snapshot between.
                    part, slot = self.capture(moved, Ty("u32"))
                else:
                    part, slot = self.capture(self.expr(operand), operand.attrs["resolved"])
                code += part
                slots.append(slot)
            destination = self.slot(ty)
            # Zero padding/inactive payloads, but equality never reads them.
            # Fields or elements that tile the slot leave nothing unwritten.
            if not (k != "variant" and sum(self.layout(t).size for t in targets) == self.layout(ty).size):
                code += self.zero(destination, ty)
            if k == "variant":
                code += self.store_tag(destination, ty, n.attrs["tag"])
            for i, (operand, slot) in enumerate(zip(operands, slots)):
                if k == "array":
                    offset = i * self.layout(ty.elem).size
                elif k == "record":
                    offset = self.layout(ty).offset("f_" + list(n.attrs["fields"])[i])
                else:
                    offset = self.layout(ty).offset("payload", "v_" + str(n.attrs["tag"]))
                source = operand.attrs["resolved"]
                value = self.adapt(local_get(slot), source, targets[i])
                code += self.write(add_offset(destination, offset), value, targets[i])
                code += self.clear(local_get(slot), source, operand)
            return code + destination
        if k == "member":
            source = n.children[0]
            source_ty = source.attrs["resolved"]
            if n.value == "len" and source_ty.name in {"array", "slice", "buffer", "str"}:
                fields = self.cached_descriptor(source, source_ty)
                if self.backend.audit_ir:
                    from . import index_audit
                    index_audit.descriptor(self, source, fields)
                if fields is not None:
                    return local_get(fields[1])
                if source_ty.name != "array":
                    return self.length(self.base_place(source), source_ty)
                # The length is a constant, but the place may still trap.
                code, base = self.reuse(self.base_place(source), source_ty)
                return code + self.length(local_get(base), source_ty)
            return self.read(self.place(n), ty)
        if k == "index" or k == "enum_borrow":
            return self.read(self.place(n), ty)
        if k == "slice":
            return self.subslice(n)
        if k in {"enum_is", "enum_take"}:
            source = n.children[0]
            source_type = source.attrs["resolved"]
            tag = n.attrs["tag"]
            if source.kind == "name" and type(tag) is int:
                word = self.name_storage(source.value)
                if isinstance(word, int):
                    search = self.search_views.get(source.attrs.get("binding"))
                    if search is not None:
                        length, _ = search
                        # bytes_find returns the view length on a miss.
                        if k == "enum_is":
                            return local_get(word) + local_get(length) + OP["i64.lt_u" if tag == 2 else "i64.ge_u"]
                        return local_get(word)
                    niche = niche_tag(self.backend.ir.records[source_type.name])
                    test = local_get(word) + niche_variant_test(tag, niche)
                    if k == "enum_is":
                        return test
                    check = b"" if self.tag_known(n) else trap_if(test + OP["i32.eqz"], self.payload_trap(n))
                    return check + local_get(word)
            code, base = self.capture(self.base_place(source), source_type)
            if type(tag) is str:
                if k == "enum_is":
                    return code + local_get(base) + load(Ty("i32"), self.layout(source_type).offset("failed")) + const(0, "i32") + OP["i32.ne"]
                if tag == "error" and self.carries_data(source_type):
                    result = self.slot(ty)
                    return code + self.caught_error(result, base, source_type) + result
                payload = add_offset(local_get(base), enum_payload(self.layout(source_type), n.attrs["tag"]))
                code += self.read(payload, ty)
                return code if n.attrs["tag"] == "error" else code + self.clear(local_get(base), source_type, source)
            test = local_get(base) + tag_is(self.backend.ir.records, source_type, n.attrs["tag"])
            if k == "enum_is":
                return code + test
            if not self.tag_known(n):
                if "tags" in n.attrs: test = self.one_of(base, source_type, n.attrs["tags"])
                code += trap_if(test + OP["i32.eqz"], self.payload_trap(n))
            payload = add_offset(local_get(base), self.layout(source_type).offset("payload", "v_" + str(n.attrs["tag"])))
            return code + self.read(payload, ty) + self.clear(local_get(base), source_type, source,
                                                              tracked=n.attrs.get("payload_left", False))
        if k == "binary" and n.value in {"==", "!="} and is_aggregate(n.children[0].attrs["resolved"]):
            code = self.byte_equality(*n.children)
            if code is None:
                code = self.equal_values(*n.children, n)
            return code + (OP["i32.eqz"] if n.value == "!=" else b"")
        if k == "call":
            return self.invoke(n)
        if k == "prefix" and n.value == "move":
            source = n.children[0]
            code, place = self.reuse(self.place(source), Ty("u32"))
            return code + self.read(local_get(place), ty) + self.clear(local_get(place), ty, source)
        return super().expr(n)

    def allocate_buffer(self, n, args, name):
        ty = n.attrs["resolved"]
        buffer_ty = ty.elem
        width = self.layout(buffer_ty.elem).size
        code, token = b"", None
        if name.startswith("allocator_"):
            code, token = self.capture(self.place(args[0].children[0]) + load(Ty("u64")), Ty("u64"))
            args, name = args[1:], name.removeprefix("allocator_").replace("buffer_", "buffer.", 1)  # allocator_buffer_fill names buffer.fill
        if name == "clone":
            source_ty = args[0].attrs["resolved"]
            part, source = self.capture(self.expr(args[0]), source_ty)
            code += part
            count = self.length(local_get(source), source_ty)
        else:
            count = self.expr(args[0] if name == "buffer.fill" else args[1])
        part, length = self.capture(count, Ty("usize"))
        code += part
        if name == "buffer.fill":
            value = self.expr(args[1])
            part, seed = self.capture(value, buffer_ty.elem)
            code += part
        result = self.slot(ty)
        payload = add_offset(result, self.layout(ty).offset("value"))
        code += self.zero(result, ty)
        # A zero length is a successful null descriptor. Check the full unsigned
        # count before multiplication, including counts that would wrap to zero.
        # An arena charges a header even for an empty block, so that growth stays in it.
        wanted = local_get(length) if token is None else local_get(length) + local_get(token) + OP["i64.or"]
        code += wanted + const(0, "i64") + OP["i64.ne"] + OP["if"] + BLOCK_VOID
        pointer = self.local(Ty("u32"))
        size = local_get(length) + const(width, "i64") + OP["i64.mul"]
        code += self.checked_buffer_allocation(local_get(length), width, provider=token,
                                               alignment=self.heap_alignment(buffer_ty)) + local_set(pointer)
        code += local_get(pointer) + OP["if"] + BLOCK_VOID
        code += payload + local_get(pointer) + memory_op("i32.store", offset=self.layout(buffer_ty).offset("data"))
        code += payload + local_get(length) + store(Ty("usize"), self.layout(buffer_ty).offset("capacity"))
        if name not in {"buffer.reserve", "slab_reserve"}:
            code += payload + local_get(length) + store(Ty("usize"), self.layout(buffer_ty).offset("len"))
        if name == "clone":
            code += local_get(pointer) + self.data(local_get(source), source_ty) + size + OP["i32.wrap_i64"] + memory_copy()
        elif name == "buffer.fill":
            # Allocation succeeded. Both addresses fit wasm32.
            cursor = self.local(Ty("u32"))
            end = self.local(Ty("u32"))
            code += local_get(pointer) + local_set(cursor)
            code += local_get(pointer) + size + OP["i32.wrap_i64"] + OP["i32.add"] + local_set(end)
            fill = self.fill_elements(cursor, end, seed, buffer_ty.elem, value, count)
            # Only an arena gets here with an empty block; the loop runs at least once.
            code += fill if token is None else local_get(length) + OP["i64.eqz"] + OP["i32.eqz"] + OP["if"] + BLOCK_VOID + fill + OP["end"]
        elif name == "buffer":
            code += local_get(pointer) + const(0, "i32") + size + OP["i32.wrap_i64"] + memory_fill()
        code += OP["else"] + self.write_static_failure(result, ty, "allocation failed", n)
        return code + OP["end"] + OP["end"] + result

    def checked_buffer_allocation(self, capacity, width, original=None, provider=None, alignment=0):
        code = capacity + const(CAP // width, "i64") + OP["i64.le_u"] + OP["if"] + VALTYPE["i32"]
        size = capacity + const(width, "i64") + OP["i64.mul"]
        if alignment: size += const(alignment, "i64") + OP["i64.add"]
        if original is not None:
            code += self.block_of(original, alignment) + size + call(self.backend.allocator.allocate_like)
        elif provider is not None:
            code += local_get(provider) + size + call(self.backend.allocator.allocate_from)
        else:
            code += size + call(self.backend.allocator.allocate)
        return self.aligned_block(code + OP["else"] + const(0, "i32") + OP["end"], alignment)

    def heap_alignment(self, buffer_ty):
        """The alignment above 16 that the heap block of a buffer type needs, or 0."""
        return self.backend.heap_alignment(buffer_ty)

    def enlarge(self, buffer_ty):
        """The call of the enlarge function for the heap alignment of buffer_ty."""
        alignment = self.heap_alignment(buffer_ty)
        return call(self.backend.allocator.aligned_enlarge[alignment] if alignment else self.backend.allocator.enlarge)

    def aligned_block(self, block, alignment):
        """The payload of a block alignment bytes longer: the next multiple of
        alignment past it, the u32 before it holding the distance back. Null stays null."""
        if not alignment: return block
        raw, payload = self.local(Ty("u32")), self.local(Ty("u32"))
        code = block + local_tee(raw) + OP["if"] + VALTYPE["i32"]
        code += local_get(raw) + const(alignment, "i32") + OP["i32.add"] + const(-alignment, "i32") + OP["i32.and"]
        code += local_tee(payload) + const(4, "i32") + OP["i32.sub"]
        code += local_get(payload) + local_get(raw) + OP["i32.sub"] + memory_op("i32.store", 2)
        return code + local_get(payload) + OP["else"] + const(0, "i32") + OP["end"]

    def block_of(self, data, alignment):
        """The block an aligned_block payload starts in; null stays null."""
        if not alignment: return data
        payload = self.local(Ty("u32"))
        code = data + local_tee(payload) + OP["if"] + VALTYPE["i32"]
        code += local_get(payload) + local_get(payload) + const(4, "i32") + OP["i32.sub"] + memory_op("i32.load", 2)
        return code + OP["i32.sub"] + OP["else"] + const(0, "i32") + OP["end"]

    def fresh_buffer_clear(self, result, ty, buffer_ty):
        """Stores clearing a reserved buffer result around its data and capacity.

        The success path stores data and capacity, so these stores leave every
        other byte (the failed flag, the length, padding) zero and the result is
        fully written without a memory.fill; the failure path still clears the
        whole result before writing its error. None when the address is not a
        plain frame slot."""
        value, buffer = self.layout(ty).offset("value"), self.layout(buffer_ty)
        return self.zero_except(result, ty, [(value + buffer.offset("data"), 4),
                                             (value + buffer.offset("capacity"), self.layout(Ty("usize")).size)])

    def write_static_failure(self, result, ty, text, n):
        """Store the code that a builtin with result type ty fails with for a message."""
        code = failure_code(self.backend.ir.records, ty, text)
        return result + const(code, "i32") + store(Ty("u32"), self.layout(ty).offset("failed"))

    def store_tag(self, destination, ty, tag):
        niche = niche_tag(self.backend.ir.records[ty.name])
        if not niche:
            return destination + const(tag, "i32") + store(Ty("u32"))
        # The payload store that follows writes the id of the other variant.
        return b"" if tag == niche else destination + const(-1, "i32") + store(Ty("u32"))

    def push_buffer(self, n, destination, item, *, full="allocation failed", error_code=None, failure_site=None):
        buffer_ty = destination.attrs["resolved"]
        element = item.attrs["resolved"]
        ty = n.attrs["resolved"]
        status_only = getattr(self, "status_only_push", None) is n
        self.status_only_push = None
        code, address = self.reuse(self.place(destination), buffer_ty)
        fields = self.scalar_record_fields(item)
        if fields is None:
            moved = self.moved_place(item)
            if moved is not None:
                # The moved binding holds the value until the element is
                # written or the value destroyed, and either clears it: no
                # snapshot is taken in between.
                part, offered = self.capture(moved, Ty("u32"))
            else:
                part, offered = self.capture(self.expr(item), element)
            code += part
            value = local_get(offered)
        else:
            part, captured = self.capture_push_fields(fields)
            code += part
            value = None
        buffer = local_get(address)
        part, index = self.capture(self.length(buffer, buffer_ty), Ty("usize"))
        code += part
        length = local_get(index)
        layout = self.layout(buffer_ty)
        capacity = buffer + load(Ty("usize"), layout.offset("capacity"))
        result = None if error_code is not None else self.slot(ty)
        if result is not None and not status_only:
            code += self.zero(result, ty)
        # A failed growth that writes a result skips the store by leaving this block; one that
        # returns its code needs none, so a propagated push runs what a push without growth ran.
        skips = full != "slab full" and error_code is None
        if skips: code += OP["block"] + BLOCK_VOID
        code += length + capacity + OP["i64.eq"] + OP["if"] + BLOCK_VOID
        if full != "slab full":
            code += buffer + length + const(1, "i64") + OP["i64.add"] + const(self.layout(buffer_ty.elem).size, "i64")
            code += self.enlarge(buffer_ty) + OP["i32.eqz"] + OP["if"] + BLOCK_VOID
        if value is not None:
            code += self.destroy(value, element) + self.clear(value, element, item)
        if error_code is not None: code += self.return_code(const(error_code, "i32"), failure_site or n)
        else:
            if status_only:
                code += self.zero(result, ty)
            code += self.write_static_failure(result, ty, full, n)
        if full != "slab full":
            if error_code is None: code += OP["br"] + uleb(2)
            code += OP["end"] + OP["end"]
        else: code += OP["else"]
        if status_only:
            code += result + const(0, "i32") + store(Ty("u32"), self.layout(ty).offset("failed"))
        if value is None:
            part, slot = self.capture(self.element(buffer, buffer_ty, length), Ty("u32"))
            code += part
            if error_code is not None and destination.kind == "name" and id(n) in self.pushed_ids:
                self.slab_addresses[destination.attrs["binding"], self.pushed_ids[id(n)]] = slot
            for word, offset, target in captured:
                code += self.write(add_offset(local_get(slot), offset), word, target)
        else:
            code += self.write(self.element(buffer, buffer_ty, length), value, element)
            code += self.clear(value, element, item)
        if result is not None and ty.elem != VOID:
            code += result + length + OP["i32.wrap_i64"] + store(ty.elem, self.layout(ty).offset("value"))
        code += buffer + length + const(1, "i64") + OP["i64.add"] + store(Ty("usize"), layout.offset("len"))
        if result is None and ty.elem != VOID:
            # A propagated slab push yields the new id, the old length.
            return code + OP["end"] + length + OP["i32.wrap_i64"]
        return code + (OP["end"] if skips or full == "slab full" else b"") + (b"" if result is None else result)

    def capture_push_fields(self, fields):
        """Stage a tiled record before the capacity check, in source order."""
        code, captured = b"", []
        for operand, offset, target in fields:
            word = self.niche_word(operand) if is_aggregate(operand.attrs["resolved"]) else self.expr(operand)
            # Pure zero and all-one words (including empty niche variants)
            # can wait until the store. Two adjacent equal words fill exactly
            # one i64, with no padding or alignment assumption.
            if target.name in {"u32", "i32"} and word in (const(0, "i32"), const(-1, "i32")):
                if captured and captured[-1][0] == word and captured[-1][1] == offset - 4:
                    wide = const(0 if word == const(0, "i32") else -1, "i64")
                    captured[-1] = (wide, offset - 4, Ty("u64"))
                    continue
            else:
                part, local = self.capture(word, target)
                code += part
                word = local_get(local)
            captured.append((word, offset, target))
        return code, captured

    def scalar_record_fields(self, n):
        """(operand, offset, type) per field of a record literal of scalars that tile it, else None."""
        ty = n.attrs["resolved"]
        if n.kind != "record" or self.owns(ty):
            return None
        fields = {f.value: f.attrs["type"] for f in self.backend.ir.records[ty.name].children}
        layout, out = self.layout(ty), []
        for name, operand in n.attrs["fields"].items():
            target = fields[name]
            if self.niche_literal(operand, target):
                out.append((operand, layout.offset("f_" + name), Ty("u32")))
                continue
            if operand.attrs["resolved"] != target or is_aggregate(target) or self.owns(target):
                return None
            out.append((operand, layout.offset("f_" + name), target))
        if sum(self.layout(target).size for _, _, target in out) != layout.size:
            return None
        return out

    def pop_buffer(self, n, destination):
        ty, buffer_ty = n.attrs["resolved"], destination.attrs["resolved"]
        code, address = self.reuse(self.place(destination), Ty("u32"))
        buffer = local_get(address)
        part, length = self.capture(self.length(buffer, buffer_ty), Ty("usize"))
        code += part
        result = self.slot(ty)
        code += self.zero(result, ty)
        code += local_get(length) + OP["i64.eqz"] + OP["if"] + BLOCK_VOID
        code += self.write_static_failure(result, ty, "buffer empty", n)
        code += OP["else"]
        part, index = self.capture(local_get(length) + const(1, "i64") + OP["i64.sub"], Ty("usize"))
        code += part
        part, element = self.capture(self.element(buffer, buffer_ty, local_get(index)), Ty("u32"))
        code += part
        payload = add_offset(result, self.layout(ty).offset("value"))
        code += self.write(payload, self.read(local_get(element), ty.elem) if not is_aggregate(ty.elem) else local_get(element), ty.elem)
        code += self.clear(local_get(element), ty.elem)
        code += buffer + local_get(index) + store(Ty("usize"), self.layout(buffer_ty).offset("len"))
        return code + OP["end"] + result

    def fill_elements(self, cursor, end, seed, element, value, count):
        """Write seed to every element from cursor up to end, which differ.

        value and count are the code that left seed and the number of
        elements. When every byte written is the same, a long run is one
        memory.fill; a short one keeps the loop, which costs less than the
        engine call. A constant count needs only one of the two."""
        width = self.layout(element).size
        loop = OP["loop"] + BLOCK_VOID + self.write(local_get(cursor), local_get(seed), element)
        loop += local_get(cursor) + const(width, "i32") + OP["i32.add"] + local_set(cursor)
        loop += local_get(cursor) + local_get(end) + OP["i32.ne"] + OP["br_if"] + uleb(0) + OP["end"]
        if is_aggregate(element) or (width != 1 and value not in ZERO_CONSTANTS):
            return loop
        size = local_get(end) + local_get(cursor) + OP["i32.sub"]
        bulk = local_get(cursor) + (local_get(seed) if width == 1 else const(0, "i32")) + size + memory_fill()
        if count[0] == 0x42 and _leb(count, 1)[1] == len(count):
            return bulk if _signed_leb(count) * width >= BULK_FILL_BYTES else loop
        long = size + const(BULK_FILL_BYTES, "i32") + OP["i32.ge_u"]
        return long + OP["if"] + BLOCK_VOID + bulk + OP["else"] + loop + OP["end"]

    def truncate_buffer(self, n, destination, count):
        buffer_ty = destination.attrs["resolved"]
        code, address = self.reuse(self.place(destination), Ty("u32"))
        part, kept = self.capture(self.expr(count), Ty("usize"))
        buffer, kept = local_get(address), local_get(kept)
        code += part + trap_if(kept + self.length(buffer, buffer_ty) + OP["i64.gt_u"],
                               self.backend.trap(n, "R004", "Length is outside its buffer"))
        return code + buffer + kept + store(Ty("usize"), self.layout(buffer_ty).offset("len"))

    def extend_buffer(self, n, destination, count, value):
        ty, buffer_ty = n.attrs["resolved"], destination.attrs["resolved"]
        code, address = self.reuse(self.place(destination), Ty("u32"))
        count = self.expr(count)
        part, more = self.capture(count, Ty("usize"))
        code += part
        value = self.expr(value)
        part, seed = self.capture(value, buffer_ty.elem)
        code += part
        buffer, layout, width = local_get(address), self.layout(buffer_ty), self.layout(buffer_ty.elem).size
        part, length = self.capture(self.length(buffer, buffer_ty), Ty("usize"))
        code += part
        result = self.slot(ty)
        code += self.zero(result, ty) + OP["block"] + BLOCK_VOID
        code += local_get(more) + buffer + load(Ty("usize"), layout.offset("capacity")) + local_get(length) + OP["i64.sub"]
        code += OP["i64.gt_u"] + OP["if"] + BLOCK_VOID
        # A count above the limit could wrap when added to the length.
        code += local_get(more) + const(CAP, "i64") + OP["i64.gt_u"] + OP["if"] + VALTYPE["i32"] + const(0, "i32") + OP["else"]
        code += buffer + local_get(length) + local_get(more) + OP["i64.add"] + const(width, "i64") + self.enlarge(buffer_ty)
        code += OP["end"] + OP["i32.eqz"] + OP["if"] + BLOCK_VOID
        code += self.write_static_failure(result, ty, "allocation failed", n) + OP["br"] + uleb(2) + OP["end"] + OP["end"]
        code += local_get(more) + OP["i64.eqz"] + OP["br_if"] + uleb(0)
        cursor, end = self.local(Ty("u32")), self.local(Ty("u32"))
        code += self.element(buffer, buffer_ty, local_get(length)) + local_tee(cursor)
        code += local_get(more) + const(width, "i64") + OP["i64.mul"] + OP["i32.wrap_i64"] + OP["i32.add"] + local_set(end)
        code += self.fill_elements(cursor, end, seed, buffer_ty.elem, value, count)
        code += buffer + local_get(length) + local_get(more) + OP["i64.add"] + store(Ty("usize"), layout.offset("len"))
        return code + OP["end"] + result

    def take_buffer_slot(self, n, destination, index, item=None):
        ty, buffer_ty = n.attrs["resolved"], destination.attrs["resolved"]
        code, address = self.reuse(self.place(destination), Ty("u32"))
        part, position = self.capture(self.expr(index), Ty("usize"))
        code += part
        if item is not None:
            part, offered = self.capture(self.expr(item), ty)
            code += part
        buffer, position = local_get(address), local_get(position)
        part, count = self.capture(self.length(buffer, buffer_ty), Ty("usize"))
        code += part
        length = local_get(count)
        # Check the initialized prefix at full width before narrowing for addressing.
        code += trap_if(position + length + OP["i64.ge_u"],
                        self.backend.trap(n, "R004", "Index is outside its buffer"))
        part, slot = self.capture(self.element(buffer, buffer_ty, position), Ty("u32"))
        code += part
        slot = local_get(slot)
        part, result = self.capture(self.read(slot, ty), ty)
        code += part
        if item is not None:
            value = local_get(offered)
            code += self.write(slot, value, ty) + self.clear(value, ty, item)
        else:
            part, last = self.capture(length + const(1, "i64") + OP["i64.sub"], Ty("usize"))
            code += part
            last = local_get(last)
            part, tail = self.capture(self.element(buffer, buffer_ty, last), Ty("u32"))
            code += part
            tail = local_get(tail)
            code += position + last + OP["i64.ne"] + OP["if"] + BLOCK_VOID
            code += self.write(slot, tail if is_aggregate(ty) else tail + load(ty), ty)
            code += OP["end"] + self.zero(tail, ty)
            code += buffer + last + store(Ty("usize"), self.layout(buffer_ty).offset("len"))
        return code + local_get(result)

    def swap_buffer_slots(self, n, destination, first, second):
        buffer_ty = destination.attrs["resolved"]
        ty = buffer_ty.elem
        code, address = self.reuse(self.place(destination), Ty("u32"))
        buffer, slots = local_get(address), []
        positions = []
        for index in (first, second):
            part, position = self.capture(self.expr(index), Ty("usize"))
            code += part
            positions.append(local_get(position))
        for position in positions:
            code += trap_if(position + self.length(buffer, buffer_ty) + OP["i64.ge_u"],
                            self.backend.trap(n, "R004", "Index is outside its buffer"))
        for position in positions:
            part, slot = self.capture(self.element(buffer, buffer_ty, position), Ty("u32"))
            code += part
            slots.append(local_get(slot))
        part, held = self.capture(self.read(slots[0], ty), ty)
        code += part + self.write(slots[0], slots[1] if is_aggregate(ty) else slots[1] + load(ty), ty)
        return code + self.write(slots[1], local_get(held), ty)

    def move_bytes(self, n, view, positions):
        ty = Ty("slice", Ty("u8"))
        code, into = self.capture(self.borrow(view), ty)
        bounds = []
        for position in positions:
            part, value = self.capture(self.expr(position), Ty("usize"))
            code += part
            bounds.append(local_get(value))
        start, end, to = bounds
        part, length = self.capture(self.length(local_get(into), ty), Ty("usize"))
        code, length = code + part, local_get(length)
        count = end + start + OP["i64.sub"]
        outside = end + length + OP["i64.gt_u"] + start + end + OP["i64.gt_u"] + OP["i32.or"]
        outside += to + length + count + OP["i64.sub"] + OP["i64.gt_u"] + OP["i32.or"]
        code += trap_if(outside, self.backend.trap(n, "R004", "Range is outside its backing storage"))
        part, data = self.capture(self.data(local_get(into), ty), Ty("u32"))
        code, data = code + part, local_get(data)
        code += data + to + OP["i32.wrap_i64"] + OP["i32.add"] + data + start + OP["i32.wrap_i64"] + OP["i32.add"]
        return code + count + OP["i32.wrap_i64"] + memory_copy()

    def store_word(self, n, view, position, value):
        bytes_type, element = Ty("slice", Ty("u8")), value.attrs["resolved"]
        row = INTEGER_TYPES[element.name]
        width = const(row.bits // 8, "i64")
        code, into = self.capture(self.borrow(view), bytes_type)
        part, at = self.capture(self.expr(position), Ty("usize"))
        code += part
        part, word = self.capture(self.expr(value), element)
        code += part
        part, length = self.capture(self.length(local_get(into), bytes_type), Ty("usize"))
        code += part
        # A length never reaches 2**63, so length - width wraps only below width.
        outside = local_get(length) + width + OP["i64.lt_u"]
        outside += local_get(at) + local_get(length) + width + OP["i64.sub"] + OP["i64.gt_u"] + OP["i32.or"]
        code += trap_if(outside, self.backend.trap(n, "R004", f"{row.bits // 8}-byte word is outside its bytes"))
        code += self.data(local_get(into), bytes_type) + local_get(at) + OP["i32.wrap_i64"] + OP["i32.add"]
        return code + local_get(word) + memory_op(row.wasm_store)

    def grow_buffer(self, n, destination, count):
        ty, buffer_ty = n.attrs["resolved"], destination.attrs["resolved"]
        code, address = self.reuse(self.place(destination), Ty("u32"))
        part, requested = self.reuse(self.expr(count), Ty("usize"))
        code += part
        buffer, capacity = local_get(address), local_get(requested)
        layout = self.layout(buffer_ty)
        width = self.layout(buffer_ty.elem).size
        result = self.slot(ty)
        code += self.zero(result, ty)
        code += capacity + buffer + load(Ty("usize"), layout.offset("capacity"))
        code += OP["i64.gt_u"] + OP["if"] + BLOCK_VOID
        original = self.data(buffer, buffer_ty) if self.backend.arena_enabled else None
        alignment = self.heap_alignment(buffer_ty)
        part, fresh = self.tee(self.checked_buffer_allocation(capacity, width, original, alignment=alignment), Ty("u32"))
        code += part + OP["if"] + BLOCK_VOID
        part, old = self.capture(self.data(buffer, buffer_ty), Ty("u32"))
        code += part
        part, length = self.capture(self.length(buffer, buffer_ty), Ty("usize"))
        code += part
        code += local_get(length) + const(0, "i64") + OP["i64.ne"] + OP["if"] + BLOCK_VOID
        code += local_get(fresh) + local_get(old) + local_get(length) + const(width, "i64")
        code += OP["i64.mul"] + OP["i32.wrap_i64"] + memory_copy() + OP["end"]
        code += buffer + local_get(fresh) + store(Ty("u32"), layout.offset("data"))
        code += buffer + capacity + store(Ty("usize"), layout.offset("capacity"))
        code += self.block_of(local_get(old), alignment) + call(self.backend.allocator.release)
        code += OP["else"] + self.write_static_failure(result, ty, "allocation failed", n)
        return code + OP["end"] + OP["end"] + result

    def append_buffer(self, n, destination, operand):
        ty, buffer_ty = n.attrs["resolved"], destination.attrs["resolved"]
        code, address = self.reuse(self.place(destination), Ty("u32"))
        buffer = local_get(address)
        slice_ty = Ty("slice", buffer_ty.elem)
        part, source = self.capture(self.borrow(operand, slice_ty), slice_ty)
        code += part
        part, count = self.capture(self.length(local_get(source), slice_ty), Ty("usize"))
        code += part
        part, length = self.capture(self.length(buffer, buffer_ty), Ty("usize"))
        code += part
        layout = self.layout(buffer_ty)
        width = self.layout(buffer_ty.elem).size
        limit = CAP // width
        result = self.slot(ty)
        code += self.zero(result, ty)
        code += local_get(count) + const(limit, "i64") + local_get(length) + OP["i64.sub"]
        code += OP["i64.gt_u"] + OP["if"] + BLOCK_VOID
        code += self.write_static_failure(result, ty, "allocation failed", n) + OP["else"]
        code += local_get(count) + OP["i64.eqz"] + OP["i32.eqz"] + OP["if"] + BLOCK_VOID
        part, needed = self.capture(local_get(length) + local_get(count) + OP["i64.add"], Ty("usize"))
        code += part
        part, capacity = self.capture(buffer + load(Ty("usize"), layout.offset("capacity")), Ty("usize"))
        code += part
        def scaled(value):
            return local_get(value) + const(width, "i64") + OP["i64.mul"] + OP["i32.wrap_i64"]
        tail = self.data(buffer, buffer_ty) + scaled(length) + OP["i32.add"]
        tail += self.data(local_get(source), slice_ty) + scaled(count) + memory_copy()
        tail += buffer + local_get(needed) + store(Ty("usize"), layout.offset("len"))
        code += local_get(needed) + local_get(capacity) + OP["i64.gt_u"] + OP["if"] + BLOCK_VOID
        code += buffer + local_get(needed) + const(width, "i64") + self.enlarge(buffer_ty)
        code += OP["if"] + BLOCK_VOID
        code += tail
        code += OP["else"] + self.write_static_failure(result, ty, "allocation failed", n) + OP["end"]
        code += OP["else"] + tail + OP["end"]
        return code + OP["end"] + OP["end"] + result

    def make_byte_builder(self, n, count):
        ty = n.attrs["resolved"]
        layout = self.layout(ty.elem)
        code, capacity = self.capture(self.expr(count), Ty("usize"))
        result = self.slot(ty)
        payload = add_offset(result, self.layout(ty).offset("value"))
        code += self.zero(result, ty)
        code += local_get(capacity) + const(0, "i64") + OP["i64.ne"] + OP["if"] + BLOCK_VOID
        part, pointer = self.capture(self.checked_buffer_allocation(local_get(capacity), 1), Ty("u32"))
        code += part + local_get(pointer) + OP["if"] + BLOCK_VOID
        code += payload + local_get(pointer) + store(Ty("u32"), layout.offset("data"))
        code += payload + local_get(capacity) + store(Ty("usize"), layout.offset("capacity"))
        code += OP["else"] + self.write_static_failure(result, ty, "allocation failed", n)
        return code + OP["end"] + OP["end"] + result

    def byte_builder_geometric_capacity(self, capacity, needed):
        code = local_get(capacity) + OP["i64.eqz"] + OP["if"] + BLOCK_VOID
        code += const(8, "i64") + local_set(capacity) + OP["else"]
        code += local_get(capacity) + const(CAP // 2, "i64") + OP["i64.le_u"] + OP["if"] + BLOCK_VOID
        code += local_get(capacity) + const(2, "i64") + OP["i64.mul"] + local_set(capacity)
        code += OP["end"] + OP["end"]
        code += local_get(capacity) + local_get(needed) + OP["i64.lt_u"] + OP["if"] + BLOCK_VOID
        return code + local_get(needed) + local_set(capacity) + OP["end"]

    def extend_byte_builder(self, n, destination, operand, *, append):
        ty, buffer_ty = n.attrs["resolved"], destination.attrs["resolved"]
        code, address = self.reuse(self.place(destination), Ty("u32"))
        buffer = local_get(address)
        if append:
            slice_ty = Ty("slice", Ty("u8"))
            part, source = self.capture(self.borrow(operand, slice_ty), slice_ty)
            code += part
            incoming = self.length(local_get(source), slice_ty)
        else:
            incoming = self.expr(operand)
        part, additional = self.capture(incoming, Ty("usize"))
        code += part
        part, length = self.capture(self.length(buffer, buffer_ty), Ty("usize"))
        code += part
        result = self.slot(ty)
        code += self.zero(result, ty)
        code += local_get(additional) + const(CAP, "i64") + local_get(length) + OP["i64.sub"]
        code += OP["i64.gt_u"] + OP["if"] + BLOCK_VOID
        code += self.write_static_failure(result, ty, "allocation failed", n) + OP["else"]
        code += local_get(additional) + const(0, "i64") + OP["i64.ne"] + OP["if"] + BLOCK_VOID
        part, needed = self.capture(local_get(length) + local_get(additional) + OP["i64.add"], Ty("usize"))
        code += part
        layout = self.layout(buffer_ty)
        part, capacity = self.capture(buffer + load(Ty("usize"), layout.offset("capacity")), Ty("usize"))
        code += part
        part, old = self.capture(self.data(buffer, buffer_ty), Ty("u32"))
        code += part
        part, data = self.capture(local_get(old), Ty("u32"))
        code += part
        part, growing = self.capture(local_get(needed) + local_get(capacity) + OP["i64.gt_u"], BOOL)
        code += part + local_get(growing) + OP["if"] + BLOCK_VOID
        code += self.byte_builder_geometric_capacity(capacity, needed)
        def allocate(size):
            if self.backend.arena_enabled:
                return local_get(old) + size + call(self.backend.allocator.allocate_like)
            return size + call(self.backend.allocator.allocate)
        code += allocate(local_get(capacity)) + local_set(data)
        retry = (local_get(data) + OP["i32.eqz"]
                 + local_get(capacity) + local_get(needed) + OP["i64.ne"] + OP["i32.and"])
        code += retry + OP["if"] + BLOCK_VOID
        code += local_get(needed) + local_set(capacity)
        code += allocate(local_get(needed)) + local_set(data)
        code += OP["end"] + OP["end"]
        code += local_get(data) + OP["if"] + BLOCK_VOID
        copy_prefix = local_get(growing) + local_get(length) + OP["i64.eqz"] + OP["i32.eqz"] + OP["i32.and"]
        code += copy_prefix + OP["if"] + BLOCK_VOID
        code += local_get(data) + local_get(old) + local_get(length) + OP["i32.wrap_i64"] + memory_copy() + OP["end"]
        if append:
            code += local_get(data) + local_get(length) + OP["i32.wrap_i64"] + OP["i32.add"]
            code += self.data(local_get(source), slice_ty) + local_get(additional) + OP["i32.wrap_i64"] + memory_copy()
        code += local_get(growing) + OP["if"] + BLOCK_VOID
        code += buffer + local_get(data) + store(Ty("u32"), layout.offset("data"))
        code += buffer + local_get(capacity) + store(Ty("usize"), layout.offset("capacity")) + OP["end"]
        if append:
            code += buffer + local_get(needed) + store(Ty("usize"), layout.offset("len"))
        code += local_get(growing) + OP["if"] + BLOCK_VOID
        code += local_get(old) + call(self.backend.allocator.release) + OP["end"]
        code += OP["else"] + self.write_static_failure(result, ty, "allocation failed", n)
        return code + OP["end"] + OP["end"] + OP["end"] + result

    def finish_byte_builder(self, n, operand):
        ty, source_ty = n.attrs["resolved"], operand.attrs["resolved"]
        code, source = self.capture(self.expr(operand), source_ty)
        address = local_get(source)
        part, length = self.capture(self.length(address, source_ty), Ty("usize"))
        code += part
        result = self.slot(ty)
        code += self.zero(result, ty)
        layout = self.layout(ty)
        keep = local_get(length) + const(0, "i64") + OP["i64.ne"]
        if self.backend.arena_enabled:
            keep += self.data(address, source_ty) + call(self.backend.allocator.allocation_domain) + OP["i32.or"]
        code += keep + OP["if"] + BLOCK_VOID
        code += result + self.data(address, source_ty) + store(Ty("u32"), layout.offset("data"))
        code += result + local_get(length) + store(Ty("usize"), layout.offset("len"))
        code += result + local_get(length) + store(Ty("usize"), layout.offset("capacity"))
        code += OP["else"] + self.data(address, source_ty) + call(self.backend.allocator.release)
        return code + OP["end"] + self.clear(address, source_ty, operand) + result

    def invoke(self, n, into=None):
        code = self.invoke_call(n, into)
        if not self.param_caches:
            return code
        # The borrow is exclusive: a callee reaches the caller's storage only
        # when this call lends it.
        lent = []
        for argument in self.backend.ir.call_parts(n)[1]:
            if argument.kind != "prefix" or argument.value != "mut":
                continue
            argument = argument.children[0]
            cache = self.env.get(argument.value) if argument.kind == "name" else None
            if isinstance(cache, int) and cache in self.param_caches and cache not in lent:
                lent.append(cache)
        flush, reload = [], []
        for cache in lent:
            pointer, ty = self.param_caches[cache]
            flush.append(self.flush_params((cache,)) + self.backend.location_mark(self.fn, "lend", pointer))
            reload.append(local_get(pointer) + self.backend.load(ty) + local_set(cache)
                          + self.backend.location_mark(self.fn, "reload", pointer))
        return b"".join(flush) + code + b"".join(reload)

    def unused_variant(self, fn, index, value):
        """May a payloadless constructor pass a dummy address to this direct call?

        A by-value nonowner enum whose parameter never appears in the body
        stays in the caller's slot (see parameter setup). It has no cleanup,
        and a bare variant without operands has no evaluation effects. Keep
        the ABI word, and keep real storage in debugger-visible builds.
        """
        if (value.children or not fn.children or self.backend.trap_reports
                or self.backend.line_table or self.backend.dwarf_slots is not None):
            return False
        param = fn.attrs["params"][index]
        ty = param.attrs["type"]
        if ty != value.attrs["resolved"] or not is_aggregate(ty) or self.owns(ty):
            return False
        binding = param.attrs["binding"]
        if binding in fn.children[0].attrs.get("live_before", ()):
            return False
        # Even unreachable address-taking can cause parameter setup to copy
        # the value. Require no reference anywhere, as in address_taken_bindings.
        pending = list(fn.children)
        while pending:
            node = pending.pop()
            if node.kind == "name" and node.attrs.get("binding") == binding:
                return False
            pending.extend(expression_children(node))
            pending.extend(node.attrs.get("body", ()))
            pending.extend(node.attrs.get("else", ()))
        return True

    def invoke_call(self, n, into=None):
        """Code calling `n`; an aggregate result lands in a fresh slot whose
        address is left on the stack, or, given `into`, at that address with
        nothing left on the stack."""
        if n.attrs.get("indirect"):
            callee, *args = n.children
            ty = n.attrs["resolved"]
            result = into if into is not None else self.slot(ty) if is_aggregate(ty) else b""
            # call_indirect consumes the table index last. Capture it first,
            # before an argument can replace the callable through a mut borrow.
            # Only cached mut parameters can change a Wasm local during an
            # expression. eager puts record operands in separate caller slots.
            signature = callee.attrs["resolved"]
            save = self.capture if self.param_caches else self.reuse
            code, target = save(self.expr(callee), signature)
            code += result + self.eager(args) + local_get(target) + self.backend.indirect_call(signature)
            return code if into is not None else code + result
        name, args = self.backend.ir.call_parts(n)
        ty = n.attrs["resolved"]
        if (name == "load_little_endian" or "__read_le__ct_" in name) and self.proven:
            word = self.guarded_word_load(n, name, args)
            if word is not None:
                return word
        if name in IO_INTRINSICS:
            from crank_lang.backends.direct_wasm.direct_wasm_io import emit_io
            return emit_io(self, n)
        if name == "view":
            return self.borrow(args[0])
        if name in INT_CHECKED_INTRINSICS:
            code, value, overflow = self.checked_arithmetic(name, args, ty.elem)
            result = self.slot(ty)
            code += self.zero(result, ty) + overflow + OP["if"] + BLOCK_VOID
            code += self.write_static_failure(result, ty, "integer overflow", n) + OP["else"]
            code += result + local_get(value) + store(ty.elem, self.layout(ty).offset("value"))
            return code + OP["end"] + result
        if name == "fail":
            return self.code_value(ty, *self.error_code(n))
        if name == "arena":
            code, budget = self.capture(self.expr(args[0]), Ty("usize"))
            result = self.slot(ty)
            payload = add_offset(result, self.layout(ty).offset("value"))
            code += self.zero(result, ty)
            part, token = self.capture(local_get(budget) + call(self.backend.allocator.arena_create), Ty("u64"))
            code += part + local_get(token) + OP["i64.eqz"] + OP["if"] + BLOCK_VOID
            code += local_get(budget) + OP["i64.eqz"] + OP["if"] + BLOCK_VOID
            code += self.write_static_failure(result, ty, "invalid arena size", n)
            code += OP["else"] + self.write_static_failure(result, ty, "allocation failed", n) + OP["end"]
            code += OP["else"] + payload + local_get(token) + store(Ty("u64")) + OP["end"]
            return code + result
        if name in {"arena_remaining", "arena_reset"}:
            token = self.place(args[0].children[0]) + load(Ty("u64"))
            return token + call(getattr(self.backend.allocator, name))
        if name == "arena_from_address":
            # A guest offset is never an embedder-owned native address.
            # Preserve the effects of both operands before refusing the grant.
            code = self.eager(args) + OP["drop"] * 2
            result = self.slot(ty)
            return code + self.zero(result, ty) + self.write_static_failure(result, ty, "allocation failed", n) + result
        if name == "arena_from_slice":
            backing = args[0].children[0]
            count = backing.attrs["resolved"].size
            code, pointer = self.capture(self.place(backing), Ty("u32"))
            result = self.slot(ty)
            payload = add_offset(result, self.layout(ty).offset("value"))
            code += self.zero(result, ty)
            part, token = self.capture(local_get(pointer) + const(count, "i64") + call(self.backend.allocator.arena_from_slice), Ty("u64"))
            code += part + local_get(token) + OP["i64.eqz"] + OP["if"] + BLOCK_VOID
            code += self.write_static_failure(result, ty, "invalid arena size" if count == 0 else "allocation failed", n)
            code += OP["else"] + payload + local_get(token) + store(Ty("u64")) + OP["end"]
            return code + result
        if name == "system_allocator":
            result = self.slot(ty)
            return self.zero(result, ty) + result
        if name == "allocator_of":
            owner, result = args[0].children[0], self.slot(ty)
            block = self.block_of(self.data(self.place(owner), owner.attrs["resolved"]), self.heap_alignment(owner.attrs["resolved"]))
            return result + block + call(self.backend.allocator.allocation_domain) + OP["i64.extend_i32_u"] + store(Ty("u64")) + result
        if name in {"arena_reserve", "allocator_reserve", "allocator_slab_reserve"}:
            buffer_ty = ty.elem
            width = self.layout(buffer_ty.elem).size
            code, token = self.capture(self.place(args[0].children[0]) + load(Ty("u64")), Ty("u64"))
            part, count = self.capture(self.expr(args[2]), Ty("usize"))
            code += part
            result = self.reserve_result_slot(n, ty)
            payload = add_offset(result, self.layout(ty).offset("value"))
            clear = self.fresh_buffer_clear(result, ty, buffer_ty)
            if clear is None:
                code += self.zero(result, ty)
            alignment = self.heap_alignment(buffer_ty)
            allocation = local_get(count) + const(CAP // width, "i64") + OP["i64.le_u"] + OP["if"] + VALTYPE["i32"]
            allocation += local_get(token) + local_get(count) + const(width, "i64") + OP["i64.mul"]
            if alignment and name.startswith("allocator_"):
                # The system allocator gives nothing for an empty request, an arena a header.
                allocation += local_get(token) + local_get(count) + OP["i64.or"] + OP["i64.eqz"] + OP["i32.eqz"]
                allocation += OP["i64.extend_i32_u"] + const(alignment, "i64") + OP["i64.mul"] + OP["i64.add"]
            elif alignment:
                allocation += const(alignment, "i64") + OP["i64.add"]
            allocation += call(self.backend.allocator.allocate_from if name.startswith("allocator_") else self.backend.allocator.arena_allocate)
            code += self.aligned_block(allocation + OP["else"] + const(0, "i32") + OP["end"], alignment)
            pointer = self.local(Ty("u32"))
            code += local_set(pointer) + local_get(pointer)
            if name.startswith("allocator_"):
                code += local_get(token) + OP["i64.eqz"] + local_get(count) + OP["i64.eqz"] + OP["i32.and"] + OP["i32.or"]
            code += OP["if"] + BLOCK_VOID + (clear or b"")
            code += payload + local_get(pointer) + store(Ty("u32"), self.layout(buffer_ty).offset("data"))
            code += payload + local_get(count) + store(Ty("usize"), self.layout(buffer_ty).offset("capacity"))
            code += OP["else"] + (b"" if clear is None else self.zero(result, ty))
            code += self.write_static_failure(result, ty, "allocation failed", n) + OP["end"]
            return code + result
        if name == "identity_token":
            return self.backend.emit_identity_token(n)
        if name == "live_allocations":
            return global_get(self.backend.allocator.live)
        if name in {"byte_builder.with_capacity_in", "allocator_byte_builder_with_capacity"}:
            code, token = self.capture(self.place(args[0].children[0]) + load(Ty("u64")), Ty("u64"))
            part, count = self.capture(self.expr(args[1]), Ty("usize"))
            code += part
            result = self.slot(ty)
            payload = add_offset(result, self.layout(ty).offset("value"))
            clear = self.fresh_buffer_clear(result, ty, ty.elem)
            if clear is None:
                code += self.zero(result, ty)
            code += local_get(count) + const(CAP, "i64") + OP["i64.le_u"] + OP["if"] + VALTYPE["i32"]
            code += local_get(token) + local_get(count) + call(self.backend.allocator.allocate_from if name.startswith("allocator_") else self.backend.allocator.arena_allocate)
            code += OP["else"] + const(0, "i32") + OP["end"]
            pointer = self.local(Ty("u32"))
            code += local_set(pointer) + local_get(pointer)
            if name.startswith("allocator_"):
                code += local_get(token) + OP["i64.eqz"] + local_get(count) + OP["i64.eqz"] + OP["i32.and"] + OP["i32.or"]
            code += OP["if"] + BLOCK_VOID + (clear or b"")
            code += payload + local_get(pointer) + store(Ty("u32"), self.layout(ty.elem).offset("data"))
            code += payload + local_get(count) + store(Ty("usize"), self.layout(ty.elem).offset("capacity"))
            code += OP["else"] + (b"" if clear is None else self.zero(result, ty))
            code += self.write_static_failure(result, ty, "allocation failed", n) + OP["end"]
            return code + result
        if name == "byte_builder.with_capacity":
            return self.make_byte_builder(n, args[0])
        if name in {"byte_builder.reserve", "byte_builder.append_slice"}:
            return self.extend_byte_builder(n, args[0].children[0], args[1],
                                       append=name == "byte_builder.append_slice")
        if name == "byte_builder.clear":
            value = args[0].children[0]
            return self.place(value) + const(0, "i64") + store(Ty("usize"), self.layout(value.attrs["resolved"]).offset("len"))
        if name == "byte_builder.into_bytes":
            return self.finish_byte_builder(n, args[0])
        if name in {"byte_builder.len", "byte_builder.capacity"}:
            field = "len" if name == "byte_builder.len" else "capacity"
            return self.base_place(args[0]) + load(ty, self.layout(args[0].attrs["resolved"]).offset(field))
        if name == "buffer.capacity":
            buffer_type = args[0].attrs["resolved"]
            return self.base_place(args[0]) + load(ty, self.layout(buffer_type).offset("capacity"))
        if name == "closure_env_address":
            buffer_type = args[0].attrs["resolved"]
            return self.base_place(args[0]) + load(Ty("u32"), self.layout(buffer_type).offset("data"))
        if name == "closure_env_read":
            if "dyn_table" in n.attrs:
                return const(self.backend.dyn_tables[n.attrs["dyn_table"]][0], "i32")
            # A ref is an address, so the environment word already is one.
            return self.expr(args[0])
        if name in {"buffer", "buffer.fill", "buffer.reserve", "slab_reserve", "clone",
                    "allocator_buffer", "allocator_buffer_fill", "allocator_clone"}:
            return self.allocate_buffer(n, args, name)
        if name == "slab_push":
            return self.push_buffer(n, args[0].children[0], args[1], full="slab full")
        if name == "slab_clear":
            value = args[0].children[0]
            return self.place(value) + const(0, "i64") + store(Ty("usize"), self.layout(value.attrs["resolved"]).offset("len"))
        if name == "buffer.push":
            return self.push_buffer(n, args[0].children[0], args[1])
        if name == "buffer.pop":
            return self.pop_buffer(n, args[0].children[0])
        if name == "buffer.replace":
            return self.take_buffer_slot(n, args[0].children[0], args[1], args[2])
        if name == "buffer.swap_remove":
            return self.take_buffer_slot(n, args[0].children[0], args[1])
        if name == "buffer.swap":
            return self.swap_buffer_slots(n, args[0].children[0], args[1], args[2])
        if name == "bytes_move":
            return self.move_bytes(n, args[0].children[0], args[1:])
        if name == "store_little_endian":
            return self.store_word(n, args[0].children[0], *args[2:])
        if name == "buffer.grow":
            return self.grow_buffer(n, args[0].children[0], args[1])
        if name == "buffer.append":
            return self.append_buffer(n, args[0].children[0], args[1])
        if name == "buffer.extend":
            return self.extend_buffer(n, args[0].children[0], args[1], args[2])
        if name == "buffer.truncate":
            return self.truncate_buffer(n, args[0].children[0], args[1])
        if name not in self.backend.functions:
            if name == "assert_equal" and is_aggregate(args[0].attrs["resolved"]):
                code = self.equal_values(*args, n)
                return code + trap_if(OP["i32.eqz"], self.backend.trap(n, "R010", "Assertion failed"))
            return super().expr(n)
        fn = self.backend.ir.functions[name]
        params = [Parameter(p.attrs["type"], p.attrs["mutable"], p.attrs.get("readonly", False)) for p in fn.attrs["params"]]
        actuals = [a.children[0] if p.mutable else a for p, a in zip(params, args)]
        steps = plan_call((a.attrs["resolved"] for a in actuals), params, self.backend.ir.records)
        if self.backend.audit_ir:
            from crank_lang.ir import sequence_verify
            sequence_verify.call(self.fn.value, n, params, self.backend.ir.records, steps)
        if not any(step.kind == StepKind.STAGE_OWNER for step in steps):
            # No argument hands an owner over, so nothing runs between the
            # operands and the call except their own adaptation: each value
            # waits on the Wasm stack in parameter order, evaluated exactly
            # when the recipe says. The result address is a frame constant and
            # holds no state, so pushing it first observes nothing.
            parts = [b""] * len(args)
            for step in steps:
                i = step.index
                if step.kind == StepKind.READONLY_BORROW:
                    parts[i] = self.readonly_address(actuals[i], step.target_type)
                elif (step.kind == StepKind.EVALUATE and actuals[i].kind == "variant"
                      and self.unused_variant(fn, i, actuals[i])):
                    parts[i] = const(0, "i32")
                elif (step.kind == StepKind.BORROW and i == 0
                      and (prefix := self.lends_buffer_prefix(fn, actuals, step.target_type))):
                    parts[i] = self.place(prefix)
                elif (step.kind == StepKind.BORROW and len(args) == 1 and not fn.attrs.get("using")
                      and self.stable_slice_member(actuals[i], step.target_type)):
                    parts[i] = self.place(actuals[i])
                elif (step.kind == StepKind.EVALUATE and self.private_records and i == len(args) - 1
                      and reads_private_record(fn, actuals, self.private_records, self.backend.ir)):
                    parts[i] = self.place(actuals[i])
                elif step.kind in {StepKind.EVALUATE, StepKind.BORROW, StepKind.MUTABLE_PLACE}:
                    parts[i] = self.argument(n, actuals[i], step)
                elif step.kind == StepKind.ADAPT:
                    if not params[i].mutable:
                        parts[i] = self.adapt(parts[i], step.source_type, step.target_type)
                elif step.kind == StepKind.INVOKE:
                    return self.plain_call(n, name, parts, into)
                elif step.kind not in {StepKind.CAPTURE_ADDRESS, StepKind.CAPTURE_VALUE}:
                    self.backend.fail(n, f"unsupported call step {step.kind}")
        code, values, originals, staged, fresh = b"", {}, {}, {}, {}
        for step in steps:
            i = step.index
            if step.kind == StepKind.READONLY_BORROW:
                value = self.readonly_address(actuals[i], step.target_type)
                part, slot = self.capture(value, Ty("u32"))
                code += part
                originals[i] = values[i] = slot
            elif step.kind in {StepKind.EVALUATE, StepKind.BORROW, StepKind.MUTABLE_PLACE}:
                scope = self.cleanup.current
                mark = scope.mark()
                value = self.argument(n, actuals[i], step)
                capture_type = (Ty("u32") if params[i].mutable else
                                step.target_type if step.kind == StepKind.BORROW else step.source_type)
                if capture_type == VOID:
                    code += value
                    values[i] = None
                else:
                    part, slot = self.capture(value, capture_type)
                    code += part
                    originals[i] = values[i] = slot
                    owner = scope.owners[mark] if len(scope.owners) == mark + 1 else None
                    if (step.kind == StepKind.EVALUATE and not params[i].mutable
                            and scope is self.cleanup.current and owner is not None and owner.temporary
                            and owner.ty == step.target_type and step.source_type == step.target_type
                            and (actuals[i].kind in {"call", "record", "array"}
                                 or (actuals[i].kind == "prefix" and actuals[i].value == "move")
                                 or (actuals[i].kind == "prefix" and actuals[i].value == "try"
                                     and actuals[i].children[0].kind == "call"))):
                        # A fresh owned value (as adopt_temporary binds) lies
                        # in a slot only this operand uses, under its own
                        # temporary owner: that owner is the staged one.
                        fresh[i] = owner
            elif step.kind == StepKind.ADAPT:
                if not params[i].mutable:
                    value = b"" if values[i] is None else local_get(values[i])
                    part, slot = self.capture(self.adapt(value, step.source_type, step.target_type), step.target_type)
                    code += part
                    values[i] = slot
            elif step.kind == StepKind.STAGE_OWNER and i in fresh:
                # Stage the temporary where it lies instead of copying it into
                # a pending slot and clearing the source.
                staged[i] = fresh[i]
            elif step.kind == StepKind.STAGE_OWNER:
                pending = self.slot(step.target_type)
                code += self.write(pending, local_get(values[i]), step.target_type)
                staged[i] = self.cleanup.current.add_owner(pending, step.target_type, temporary=True)
                part, values[i] = self.capture(pending, step.target_type)
                code += part
            elif step.kind == StepKind.CLEAR_SOURCE:
                if not (i in fresh and staged.get(i) is fresh[i]):
                    code += self.clear(local_get(originals[i]), step.source_type, actuals[i])
            elif step.kind == StepKind.HANDOFF_OWNER:
                pending = local_get(values[i])
                owners = self.cleanup.current.owners
                position = next((at for at, owner in enumerate(owners) if owner is staged.get(i)), None)
                if position is not None:
                    # The staged slot is this call's own: the callee takes it
                    # as it lies once the caller no longer destroys it, so no
                    # snapshot is copied and no slot is zeroed.
                    del owners[position]
                    continue
                part, values[i] = self.capture(self.read(pending, step.target_type), step.target_type)
                code += part + self.clear(pending, step.target_type, actuals[i])
            elif step.kind in {StepKind.CAPTURE_ADDRESS, StepKind.CAPTURE_VALUE}:
                pass
            elif step.kind == StepKind.INVOKE:
                internal = name in self.backend.internal_results
                if into is not None:
                    result = into
                else:
                    result = self.slot(ty) if is_aggregate(ty) and not internal else None
                if result is not None:
                    code += result
                code += b"".join(local_get(values[j]) for j in range(len(args)))
                required = fn.attrs.get("using")
                if required:
                    code += next(address for cap, address in reversed(self.capabilities) if cap == required)
                code += self.backend.debug_call(n, self.backend.functions[name])
                if into is not None:
                    return code
                if internal:
                    code = self.internal_result(n, code, ty)
                if result is not None:
                    code += result
            else:
                self.backend.fail(n, f"unsupported call step {step.kind}")
        return code

    def plain_call(self, n, name, parts, into):
        """Invoke a direct language call after planning its non-owning operands."""
        fn = self.backend.ir.functions[name]
        ty = n.attrs["resolved"]
        internal = name in self.backend.internal_results
        if into is not None:
            result = into
        else:
            result = self.slot(ty) if is_aggregate(ty) and not internal else b""
        code = result + b"".join(parts)
        required = fn.attrs.get("using")
        if required:
            code += next(address for cap, address in reversed(self.capabilities) if cap == required)
        code += self.backend.debug_call(n, self.backend.functions[name])
        if into is not None:
            return code
        return self.internal_result(n, code, ty) if internal else code + result

    def argument(self, n, actual, step):
        """Code evaluating one EVALUATE, BORROW or MUTABLE_PLACE call operand."""
        # Mutable slices borrow storage into their own copied descriptor.
        if step.kind == StepKind.BORROW or (step.kind == StepKind.MUTABLE_PLACE and step.target_type.name == "slice"):
            return self.borrow(actual, step.target_type)
        if step.kind == StepKind.MUTABLE_PLACE:
            if step.source_type != step.target_type:
                injection = n.attrs.get("allocator_injections", {}).get(step.index)
                if not (step.target_type == Ty("Allocator") and injection == step.source_type
                        and step.source_type.name in {"Arena", "SystemAllocator"}):
                    self.backend.fail(actual, "mutable argument must match its parameter's storage type")
            return self.place(actual)
        return self.expr(actual)

    def may_write_index(self, node, binding):
        return may_write_index(node, binding, self.fact_blockers)

    def result_below_parameters(self, call):
        """Parameter positions whose length bounds the result of `call` (see bounds_facts)."""
        return callee_result_bounds(call, self.backend.ir, self.__dict__.setdefault("result_bounds", {}))

    def enter_branch(self, n, holds):
        """Add the facts of the then-branch (holds) or else-branch of the if `n`."""
        saved = self.proven
        if not n.attrs.get("match_scope"):
            self.proven = saved | branch_facts(n, self.slice_fields, self.bound_aliases, holds)
            if holds: self.proven = self.proven | transitive_facts(n.children[0], saved)
            if self.backend.audit_ir:
                from crank_lang.backends.direct_wasm import guard_audit
                guard_audit.edge(self, n.children[0], holds, self.proven - saved, prior=saved if holds else ())
        return saved

    def leave_branch(self, saved):
        self.proven = saved

    def repeated_block(self, body):
        with self.cleanup.unchanged_owners(): return self.block(body)

    def loop_body_end(self, n):
        self.loop_end_facts = (n, self.proven)

    def statement(self, n):
        # `i + k < len` holds and a length fits its type, so the step cannot
        # overflow (see bounds_facts.exact_step); nor can that of a range loop,
        # which runs only under i < end.
        self.exact_step = n if n.attrs.get("range_step") or exact_step(n, self.proven) else None
        if self.exact_step is n and self.backend.audit_ir and not n.attrs.get("range_step"):
            from crank_lang.ir import loop_verify
            loop_verify.increment(self.fn.value, n, self.proven)
        entry = self.proven
        stepped = stepped_facts(n, self.proven, self.fact_blockers)
        if self.slice_fields and self.proven:
            stepped = stepped | guarded_step_facts(n, self.proven, self.slice_fields, self.bound_aliases, self.fact_blockers)
        outer_sure, outer_learned = self.__dict__.get("sure_indexes", set()), self.__dict__.get("learned", set())
        self.sure_indexes = sure_indexes(n)
        self.learned = set()
        written = self.may_write_index
        # An upper bound survives a statement that only lowers its index.
        self.proven = {fact for fact in self.proven if fact_survives(fact, n, written, self.fact_blockers)}
        if self.backend.audit_ir:
            bounds_audit.retained(self.fn.value, (n,), self.proven, target="direct-wasm")
        self.bound_aliases = retained_guard_aliases(self.bound_aliases, n, written)
        if self.backend.audit_ir and self.bound_aliases:
            from crank_lang.backends.direct_wasm import guard_audit
            guard_audit.retained_aliases(self, n)
        self.element_addresses = {key: local for key, local in self.element_addresses.items()
                                  if not written(n, key[1])}
        code = self.cache_element_addresses(n)
        # Facts found inside a nested body never outlive it.
        saved, saved_addresses = self.proven, self.element_addresses
        if n.kind == "while":
            self.pending_loop_facts = (n.children[0], bound_facts(n.children[0], self.slice_fields, self.bound_aliases)
                                       | transitive_facts(n.children[0], self.proven))
            if self.backend.audit_ir:
                from crank_lang.backends.direct_wasm import guard_audit
                guard_audit.edge(self, n.children[0], True, self.pending_loop_facts[1] - saved, prior=saved)
        code += self.statement_body(n)
        if n.kind == "bind" and n.attrs.get("binding") in self.loop_views:
            # Load the completed snapshot at its declaration. A fresh local
            # in an outer loop therefore refreshes both fields before the
            # inner loop. Element reads still use the backing memory.
            code += self.slice_setup(n, n.attrs["resolved"], self.env[n.value])
        if self.backend.audit_ir and n.kind == "bind" and "binding" in n.attrs:
            self.audited_bound_declarations[n.attrs["binding"]] = n
        # An index that was checked on every path through the statement stays
        # below the length until something may write it. A nested statement
        # keeps its own checked reads, so restore the enclosing ones.
        learned = {fact for fact in self.learned if not fact_written(fact, n, written)}
        self.sure_indexes, self.learned = outer_sure, outer_learned
        self.pending_loop_facts, self.element_addresses = None, saved_addresses
        results = call_result_facts(n, self.slice_fields, self.result_below_parameters) if self.slice_fields else set()
        if self.backend.audit_ir:
            from crank_lang.backends.direct_wasm import guard_audit
            from crank_lang.ir import call_bounds_audit
            guard_audit.checked_reads(self.fn.value, n, learned)
            call_bounds_audit.bound(self.fn.value, self.backend.ir, n, self.slice_fields, results, target="direct-wasm")
        input_facts = saved | learned | stepped | results
        self.proven = set(facts_after_statement(n, input_facts, self.slice_fields, self.bound_aliases, written))
        if self.backend.audit_ir:
            bounds_audit.learned(self.fn.value, n, input_facts, self.proven, target="direct-wasm")
            fresh = self.proven - input_facts
            if fresh:
                assertion = n.kind == "expr"
                guard = n.children[0].children[1] if assertion else n.children[0]
                holds = assertion or (n.kind == "if" and not (
                    n.attrs["body"] and n.attrs["body"][-1].kind in {"return", "break", "continue"}))
                guard_audit.edge(self, guard, holds, fresh)
        length = length_fact(n, self.slice_fields) or sum_fact(n, saved)
        if length is not None and length[1] not in self.fact_blockers:
            if self.backend.audit_ir:
                bounds_audit.assigned(self.fn.value, n, saved, self.slice_fields, (length,), target="direct-wasm")
            self.proven.add(length)
        floor = floor_fact(n) if self.slice_fields else None
        if floor is not None and floor[1] not in self.fact_blockers:
            if self.backend.audit_ir:
                bounds_audit.assigned(self.fn.value, n, saved, self.slice_fields, (floor,), target="direct-wasm")
            self.proven.add(floor)
        copied = copy_facts(n, saved, self.fact_blockers) if self.slice_fields else ()
        if copied:
            if self.backend.audit_ir:
                bounds_audit.assigned(self.fn.value, n, saved, self.slice_fields, copied, target="direct-wasm")
            self.proven |= copied
        end = self.__dict__.get("loop_end_facts")
        if n.kind == "while" and end is not None and end[0] is n:
            self.proven |= loop_invariant_facts(n, entry, end[1], written)
        self.loop_end_facts = None
        alias = guard_alias(n, self.slice_fields, self.bound_aliases, self.address_taken)
        if alias is not None:
            if self.backend.audit_ir:
                guard_audit.alias_source(self, n, alias)
            self.bound_aliases[n.attrs["binding"]] = alias
        return code

    def verified_operand(self, index, operand, offset=0, *, source=None, size=None):
        code = self.index_value(operand)
        if self.backend.audit_ir:
            from . import index_audit
            index_audit.evidence(self, index, code, offset, source=source, size=size)
        return code

    def proven_index(self, source, index):
        """The unchecked i64 index when a fact puts it below the length, else None."""
        if call_index_proven(source.attrs.get("binding"), index, self.result_below_parameters):
            if self.backend.audit_ir:
                from crank_lang.ir import call_bounds_audit
                call_bounds_audit.index(self.fn.value, self.backend.ir, source.attrs.get("binding"), index,
                                        target="direct-wasm")
            return self.verified_operand(index, index, source=source)
        view = source.attrs.get("binding")
        if self.backend.no_trap:
            length = minimum_view_length(self.proven, view)
            if proven_no_trap_index(index, length):
                if self.backend.audit_ir:
                    bounds_audit.no_trap_index(self.fn.value, index, length, facts=self.proven, view=view,
                                               target="direct-wasm")
                return self.verified_operand(index, index, source=source)
        parsed = view_index_proven(self.proven, view, index)
        if parsed is None:
            return None
        if self.backend.audit_ir:
            bounds_audit.element(self.fn.value, index, view, self.proven, parsed, target="direct-wasm")
        # `index + offset < len` holds, so the checked addition cannot overflow;
        # a negative offset comes with a floor that rules out the wrap.
        name, offset = parsed
        code = self.verified_operand(index, name, offset, source=source)
        if offset < 0:
            return code + const(-offset, "i64") + OP["i64.sub"]
        return code + const(offset, "i64") + OP["i64.add"] if offset else code

    @staticmethod
    def element_key(source, index):
        if source.kind != "name" or "binding" not in source.attrs:
            return None
        if index.kind == "name" and "binding" in index.attrs:
            return source.attrs["binding"], index.attrs["binding"], 0
        if (index.kind == "binary" and index.value == "+" and index.children[0].kind == "name"
                and "binding" in index.children[0].attrs and index.children[1].kind == "literal"):
            return source.attrs["binding"], index.children[0].attrs["binding"], index.children[1].value
        return None

    def cache_element_addresses(self, n):
        """Compute once the address of each fixed-array element `n` indexes in range.

        The address is pure, so it may run ahead of the statement; it serves
        this and later statements until one may write the index. Only
        statements whose operands cannot introduce a binding are scanned.
        """
        if n.kind not in {"bind", "assign", "while"}:
            return b""
        code, pending = b"", list(expression_children(n))
        while pending:
            item = pending.pop()
            pending.extend(expression_children(item))
            if item.kind != "index":
                continue
            source, index = item.children
            ty, key = source.attrs["resolved"], self.element_key(source, index)
            if (key is None or ty.name != "array" or key in self.element_addresses
                    or self.cached_slice(source) is not None):
                continue
            if self.backend.audit_ir:
                from . import index_audit
                proven = index_audit.proven(self, source, index, ty.size)
            else:
                proven = self.proven_array_index(index, ty.size)
            if proven is None:
                continue
            local = self.local(ty)
            base = self.base_place(source)
            result = self.element(base, ty, proven)
            if self.backend.audit_ir:
                index_audit.address(self, item, base, proven, result)
            code += result + local_set(local)
            self.element_addresses = {**self.element_addresses, key: local}
        return code

    def proven_array_index(self, index, size):
        """The unchecked i64 index into a fixed array of `size` elements, else None.

        A literal index below the size, an unsigned `x & K` (possibly
        widened to usize) with a literal K below the size, or a usize `i` or
        `i + k` that a fact `i < limit` keeps below it (see
        bounds_facts.array_index_proven).
        """
        mask = masked_limit(index)
        if mask is None and index.kind == "name":
            mask = self.masked_bindings.get(index.attrs.get("binding"))
        if mask is not None and mask < size:
            if self.backend.audit_ir:
                bounds_audit.mask(self.fn.value, index, size, mask, self.audited_bound_declarations)
            return self.verified_operand(index, index, size=size)
        if self.backend.no_trap and proven_no_trap_index(index, size):
            if self.backend.audit_ir:
                bounds_audit.no_trap_index(self.fn.value, index, size, target="direct-wasm")
            return self.verified_operand(index, index, size=size)
        if not array_index_proven(self.proven, index, size, self.fact_blockers):
            return None
        if self.backend.audit_ir:
            bounds_audit.array(self.fn.value, index, size, self.proven, self.fact_blockers, target="direct-wasm")
        if index.kind == "literal":
            return self.verified_operand(index, index, size=size)
        # `index + offset < size` holds, so the checked addition cannot overflow.
        if index.kind in {"name", "member", "cast"}:
            return self.verified_operand(index, index, size=size)
        name, offset = index.children[0], index.children[1].value
        code = self.verified_operand(index, name, offset, size=size)
        return code + const(offset, "i64") + OP["i64.add"] if offset else code

    def statement_body(self, n):
        mark = self.cleanup.current.mark()
        code = self.emit_statement(n)
        if n.kind not in {"return", "break", "continue"}:
            code += self.release_temporaries(mark)
        return code

    def bind_address(self, binding, pointer):
        self.env[binding.value] = local_get(pointer)
        if self.backend.dwarf_slots is not None:
            from crank_lang.backends.direct_wasm.wasm_dwarf import AliasSlot
            self.backend.dwarf_slots[id(binding)] = AliasSlot(pointer, self.backend.stack_global)

    def emit_statement(self, n):
        k = n.kind
        if k == "drop" and "arm_tags" in n.attrs:
            # As in the C backend: no owner and no tag is left for the end of the match.
            address, (tag, plan) = self.bindings[n.attrs["binding"]], self.backend.destruction.ignored(n)
            if tag is None: code = self.destroy(address, plan.ty, plan=plan)
            else:
                offset = self.layout(n.attrs["type"]).offset("payload", "v_" + str(tag))
                code = self.destroy(add_offset(address, offset), plan.ty, dead=True) + address + const(0, "i32") + store(Ty("u32"))
            if n.attrs["forgotten"]: self.cleanup.forget(address)
            return code
        if k == "drop":
            if n.attrs["binding"] in self.taken_held: return b""
            if not self.backend.destruction.calls_drop(n.attrs["type"]):
                # Liveness drops a binding after its last use: nothing reads it
                # again but its scope's destroy, which only tests owned pointers.
                return self.destroy(self.bindings[n.attrs["binding"]], n.attrs["type"], disarm=True)
            address = self.bindings[n.attrs["binding"]]
            if self.cleanup.forgotten(address): return b""  # moved before its last use
            code = self.destroy(address, n.attrs["type"]); self.cleanup.forget(address)
            return code
        if k in {"break", "continue"}:
            depth = next(depth for depth, label in reversed(self.loop_depths) if n.value in {None, label})
            return self.emit_unwind(depth, site=n, edge=k) + super().statement(n)
        if k in {"while", "for"}:
            self.loop_depths.append((len(self.cleanup), n.attrs.get("label")))
            code = self.for_loop(n) if k == "for" else self.copy_rounds(n) + super().statement(n)
            self.loop_depths.pop()
            return code
        if k == "with":
            # The initializer produces an aggregate snapshot in this frame, even
            # for "with C = context". Calls borrow that snapshot for the block.
            code, address = self.capture(self.expr(n.children[0]), Ty(n.value))
            self.capabilities.append((n.value, local_get(address)))
            code += self.block(n.attrs["body"])
            self.capabilities.pop()
            return code
        if k == "defer":
            self.cleanup.current.defer(n.children[0], self.env, self.capabilities)
            return b""
        if k == "destructure" and "layouts" in n.children[0].attrs: return self.take_shared(n)
        if k == "destructure":
            # Capture once, copy every field with no cleanup point between, disarm
            # the whole source once, and only then register the bound owners.
            record = n.attrs["resolved"]
            code, source = self.capture(self.expr(n.children[0]), record)
            layout = self.layout(record)
            bound = []
            for b in n.attrs["bindings"]:
                fty = b.attrs["resolved"]
                slot = self.slot(fty)
                field = add_offset(local_get(source), layout.offset("f_" + b.attrs["field"]))
                code += self.write(slot, field if is_aggregate(fty) else field + self.backend.load(fty), fty)
                bound.append((b, slot, fty))
            if n.attrs["owning"]:
                code += self.clear(local_get(source), record, n.children[0])
            for b, slot, fty in bound:
                self.env[b.value] = slot
                if self.owns(fty):
                    self.cleanup.current.add_owner(slot, fty)
                    self.bindings[b.attrs["binding"]] = slot
            return code
        if k == "bind":
            ty = n.attrs["resolved"]
            source = n.children[0]
            mask = masked_limit(source) if not n.attrs.get("mutable") else None
            if mask is not None and "binding" in n.attrs:
                # An immutable `let b = (x & K) as usize` stays at most K, so
                # it indexes a fixed array of more than K elements unchecked.
                self.masked_bindings = {**self.masked_bindings, n.attrs["binding"]: mask}
            if n.attrs.get("borrow_alias"):
                code, pointer = self.capture(self.place(n.children[0]), Ty("u32"))
                self.bind_address(n, pointer)
                return code
            if source.kind == "enum_take" and self.search_views:
                scrutinee = source.children[0]
                search = self.search_views.get(scrutinee.attrs.get("binding"))
                if search is not None:
                    length, base = search
                    if base is not None:
                        return self.bind_split_pair(n, scrutinee, base, length)
            if n.attrs.get("match_scrutinee") and source.kind == "call":
                search = self.search_match(n, source)
                if search is not None:
                    return search
            if n.attrs.get("match_scrutinee") and niche_tag(self.backend.ir.records.get(ty.name)) and not self.owns(ty):
                # A by-value niche match only tests this word or extracts its
                # id. Capture it once before any arm runs. Borrowed matches
                # keep their address so an arm can borrow the original field.
                value = (self.niche_word(source) if self.niche_literal(source, ty)
                         else self.base_place(source) + load(Ty("u32")))
                code, word = self.capture(value, Ty("u32"))
                self.env[n.value] = word
                return code
            if self.can_promote(n, ty):
                if is_id(ty) and not n.attrs.get("mutable") and source.kind == "prefix" and source.value == "try":
                    self.pushed_ids[id(source.children[0])] = n.attrs["binding"]
                return super().statement(n)
            if self.element_alias(n, ty):
                # The element cannot change while the binding is in scope, so
                # bind its address instead of copying it into the frame.
                code, pointer = self.capture(self.place(n.children[0]), Ty("u32"))
                self.bind_address(n, pointer)
                return code
            if self.plain_alias(n, ty):
                code, pointer = self.capture(self.place(n.children[0]), Ty("u32"))
                self.bind_address(n, pointer)
                self.frozen.add(n.attrs["binding"])
                return code
            if self.held_in_locals(n, ty): return self.hold_result(n, ty)
            hand_over = self.hand_over_binding(n, ty)
            if hand_over:
                self.reserve_destination = n.children[0].children[0]
            adopted = self.adopt_temporary(n.children[0], ty) if not n.attrs.get("arena_backing_storage") else None
            if hand_over:
                # The reserve consumed the destination iff it built in the caller's slot.
                built_in_place = self.reserve_destination is None
                self.reserve_destination = None
                if built_in_place and adopted is not None and self.adopted_where_it_lies:
                    self.handed_over = (n.attrs["binding"], adopted[1])
            if adopted is not None:
                code, address = adopted
                self.env[n.value] = address
                self.cleanup.current.add_owner(address, ty)
                self.bindings[n.attrs["binding"]] = address
                return code
            taken = self.take_held(n.children[0], ty) if not n.attrs.get("arena_backing_storage") else None
            if taken is not None:
                code, address = taken
                self.env[n.value] = address
                self.cleanup.current.add_owner(address, ty)
                self.bindings[n.attrs["binding"]] = address
                return code
            init = n.children[0]
            if (init.kind == "enum_take" and is_aggregate(ty) and init.attrs.get("resolved") == ty
                    and not (init.attrs["tag"] == "error" and self.carries_data(init.children[0].attrs["resolved"]))
                    and not self.owns(ty) and not n.attrs.get("mutable") and not n.attrs.get("arena_backing_storage")
                    and n.attrs.get("binding") not in self.address_taken
                    and init.children[0].kind == "name" and not self.owns(init.children[0].attrs["resolved"])
                    and init.children[0].attrs.get("binding") in self.immutable_bindings()):
                # The payload of an immutable scrutinee cannot change while
                # the binding is in scope: bind its address, as element_alias does.
                source = init.children[0]
                source_type = source.attrs["resolved"]
                code, base = self.capture(self.base_place(source), source_type)
                if not self.tag_known(init):
                    code += trap_if(self.one_of(base, source_type, init.attrs.get("tags", (init.attrs["tag"],))) + OP["i32.eqz"],
                                    self.payload_trap(init))
                offset = enum_payload(self.layout(source_type), init.attrs["tag"])
                part, pointer = self.capture(add_offset(local_get(base), offset), Ty("u32"))
                self.env[n.value] = local_get(pointer)
                return code + part
            if (init.kind == "slice" and ty.name == "slice" and init.attrs.get("resolved") == ty
                    and not n.attrs.get("mutable") and not n.attrs.get("arena_backing_storage")):
                # A subslice descriptor is built in a slot only this
                # expression uses; the immutable binding keeps it there.
                code, pointer = self.capture(self.expr(init), Ty("u32"))
                self.env[n.value] = local_get(pointer)
                return code
            address = self.slot(ty, alignment=16 if n.attrs.get("arena_backing_storage") else None)
            track_initializer = self.backend.line_table and n.attrs.get("mutable") and ty.name in SCALARS
            debug_slot = self.backend.dwarf_slots is not None and (
                ty.name in SCALARS or ((ty.name == "array" or ty.name in self.backend.ir.records) and not self.owns(ty)))
            if debug_slot or track_initializer:
                # The initializer can reserve more storage. Capture this slot now.
                frame_offset = self.frame_size - self.layout(ty).size
            code = self.initialize_binding(address, init, ty)
            if debug_slot and code.startswith(address):
                from crank_lang.backends.direct_wasm.wasm_dwarf import FrameSlot
                from crank_lang.backends.direct_wasm.wasm_code import fold_offsets
                # Match the entire initializer, including every field store.
                # A rewrite can fold address additions into the stores.
                if ty.name not in SCALARS:
                    folded = fold_offsets(code)
                elif code.endswith(store(ty)):
                    value = code[len(address):-len(store(ty))]
                    folded = local_get(self.frame) + value + store(ty, frame_offset)
                else:
                    folded = None
                if folded is not None:
                    self.backend.dwarf_slots[id(n)] = FrameSlot(
                        self.frame, self.backend.stack_global, frame_offset, (bytes(code), bytes(folded)))
            if track_initializer:
                self.debug_frame = True
                if code.startswith(address) and code.endswith(store(ty)):
                    code += self.backend.location_mark(self.fn, "initialize", frame_offset)
            # Generate initializer before shadowing its name.
            self.env[n.value] = address
            if self.owns(ty):
                self.cleanup.current.add_owner(address, ty)
                self.bindings[n.attrs["binding"]] = address
            return code
        if k == "assign" and n.attrs.get("replaces_owner"):
            lhs, rhs = n.children
            ty = lhs.attrs["resolved"]
            code, offered = self.capture(self.expr(rhs), ty)
            part, address = self.reuse(self.place(lhs), Ty("u32"))
            code += part
            slot, value = local_get(address), local_get(offered)
            if lhs.kind == "name" and self.backend.destruction.calls_drop(ty) and self.cleanup.forgotten(self.env[lhs.value]):
                code += self.write(slot, value, ty) + self.clear(value, ty, rhs)  # the old value was moved
                self.cleanup.renew(self.env[lhs.value])
                return code
            return code + self.destroy(slot, ty) + self.write(slot, value, ty) + self.clear(value, ty, rhs)
        if k == "assign":
            lhs, rhs = n.children
            if lhs.kind == "name" and isinstance(self.name_storage(lhs.value), int):
                return super().statement(n)
            ty = lhs.attrs["resolved"]
            if (n.value == "=" and lhs.kind == "name" and lhs.attrs.get("binding") in self.private_records
                    and rhs.kind == "call" and rhs.attrs["resolved"] == ty):
                direct = self.replace_private_record(lhs, rhs, ty)
                if direct is not None:
                    return direct
            if n.value == "=" and self.niche_literal(rhs, ty):
                return self.place(lhs) + self.niche_word(rhs) + store(Ty("u32"))
            # The resolved address, the snapshot and the evaluated value wait
            # on the Wasm stack in the order the store consumes them.
            code = self.place(lhs)
            if n.value != "=":
                code, dest = self.tee(code, Ty("u32"))
                code += self.read(local_get(dest), ty)
            # A slice assignment replaces the descriptor, not its backing data.
            # Borrow arrays before capture so writes through the new view reach
            # the original RHS storage rather than an aggregate snapshot.
            value = self.expression_as(rhs, ty)
            if n.value != "=" and self.__dict__.get("exact_step") is n:
                code += value + OP[value_type(ty) + ".add"]
            elif n.value != "=":
                code += self.numeric_operands("arithmetic", (n.value[:-1], ty.name), n, [value], stacked=1)
            else:
                code += value
            return code + self.store_value(ty)
        if k == "return":
            ty = self.fn.attrs["return"]
            if self.ires:
                return self.ires_return(n)
            code = b""
            handed = self.return_handed_over(n, ty)
            if handed is not None:
                code = handed
            elif n.children:
                # Slice results borrow the original backing before the descriptor
                # is copied out; an array snapshot would die with this frame.
                if is_aggregate(ty):
                    code = self.return_aggregate(n.children[0], ty)
                else:
                    code = self.expression_as(n.children[0], ty)
            elif ty.name == "error":
                code = self.zero(local_get(0), ty)
            # A scalar result waits on the Wasm stack: cleanup is stack-neutral
            # and cannot reach a value that is already evaluated.
            return code + self.emit_unwind(0, site=n, edge="return") + self.epilogue() + OP["return"]
        if k == "if" and n.attrs.get("match_scope") and not n.attrs.get("range_scope"):
            return self.block(n.attrs["body"])
        return super().statement(n)

    def copy_rounds(self, n):
        """Code in front of a loop that only copies elements: all rounds at once where that is the same (copy_loops)."""
        loop = copy_loop(n)
        if loop is None or self.backend.line_table: return b""
        slot = self.name_storage(loop.index.value)
        if not isinstance(slot, int): return b""
        index = local_get(slot)
        opening, end = self.reuse(self.expr(loop.end), Ty("usize"))
        end = local_get(end)
        rounds = end + index + OP["i64.sub"]
        # Signed: one test, false too where the index is behind the end.
        opening += rounds + const(BULK_ROUNDS, "i64") + OP["i64.ge_s"] + OP["if"] + BLOCK_VOID
        code, tests, addresses = b"", [], []
        for side in (loop.to, loop.source):
            ty = side.run.attrs["resolved"]
            fields = self.cached_descriptor(side.run, ty)
            if self.backend.audit_ir:
                from . import index_audit
                index_audit.descriptor(self, side.run, fields)
            if fields is not None: data, length = map(local_get, fields)
            else:
                part, base = self.reuse(self.base_place(side.run), ty)
                code += part
                data, length = self.data(local_get(base), ty), self.length(local_get(base), ty)
            first, last = index, end
            if side.offset is not None:
                part, offset = self.capture(self.expr(side.offset), Ty("usize"))
                code += part
                offset = local_get(offset)
                step = OP["i64.add" if side.sign == "+" else "i64.sub"]
                part, last = self.capture(end + offset + step, Ty("usize"))
                code += part
                first, last = index + offset + step, local_get(last)
                # No round's index wraps: neither the last sum nor the first difference does.
                tests.append((last if side.sign == "+" else index) + offset + OP["i64.ge_u"])
            if not within(side, loop): tests.append(last + length + OP["i64.le_u"])
            stride = self.layout(ty.elem).size
            part, address = self.capture(data + indexed_offset(first, stride) + OP["i32.add"], Ty("u32"))
            code += part
            addresses.append(local_get(address))
        to, source = addresses
        size = rounds + OP["i32.wrap_i64"] + (const(stride, "i32") + OP["i32.mul"] if stride != 1 else b"")
        # to - source wraps when to is lower: then no store reaches what a later round reads.
        tests.append(to + source + OP["i32.sub"] + size + OP["i32.ge_u"])
        code += tests[0] + b"".join(test + OP["i32.and"] for test in tests[1:]) + OP["if"] + BLOCK_VOID
        copied = self.copy_words(to, source, size) if self.calls_nothing() else to + source + size + memory_copy()
        code += copied + end + local_set(slot) + OP["end"]
        return opening + code + OP["end"]

    def calls_nothing(self):
        """Whether the function is only its own code. An engine saves registers at the start of a function
        that a memory.copy may leave, which a short run of a small copying function then pays for too."""
        if "calls_none" not in self.__dict__:
            self.calls_none = not any(node.kind == "call" for node in nodes(self.fn.children))
        return self.calls_none

    def copy_words(self, to, source, size):
        """At least 16 bytes in words of 8, to lower addresses or without an overlap. The last word is
        read first, as the others may write over it."""
        code, last = self.capture(source + size + OP["i32.add"] + const(8, "i32") + OP["i32.sub"] + memory_op("i64.load", 0), Ty("u64"))
        part, stop = self.capture(to + size + OP["i32.add"] + const(8, "i32") + OP["i32.sub"], Ty("u32"))
        stop, step = local_get(stop), const(8, "i32") + OP["i32.add"]
        code += part + OP["loop"] + BLOCK_VOID + to + source + memory_op("i64.load", 0) + memory_op("i64.store", 0)
        code += source + step + local_set(_leb(source, 1)[0]) + to + step + local_tee(_leb(to, 1)[0])
        return code + stop + OP["i32.lt_u"] + OP["br_if"] + uleb(0) + OP["end"] + stop + local_get(last) + memory_op("i64.store", 0)

    def for_loop(self, n):
        source = n.children[0]
        ty = source.attrs["resolved"]
        by_address = n.attrs["mutable"] or n.attrs.get("borrow_alias")
        fields = self.cached_slice(source) if not by_address else None
        if self.backend.audit_ir and not by_address:
            from . import index_audit
            index_audit.descriptor(self, source, fields)
        if fields is None:
            # A static table never changes, so the loop reads it in place.
            in_place = by_address or source.kind == "static_table"
            source_code = self.expr(source) if ty.name == "slice" else self.place(source) if in_place else self.expr(source)
            code, base = self.reuse(source_code, ty)
            part, length = self.capture(self.length(local_get(base), ty), Ty("usize")); code += part
            index = self.local(Ty("usize"))
            code += const(0, "i64") + local_set(index)
            code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
            code += local_get(index) + local_get(length) + OP["i64.ge_u"] + OP["br_if"] + uleb(1)
            address = self.element(local_get(base), ty, local_get(index))
            step = local_get(index) + const(1, "i64") + OP["i64.add"] + local_set(index) + OP["br"] + uleb(0)
        else:
            # A cached slice has fixed data and length. Even empty records
            # and zero-length arrays have positive physical size. At round i
            # the cursor is data + i * stride. The entire slice fits in wasm32
            # memory, so its byte length is at most 2**32 - data and the
            # one-past address may be 2**32, which an i32 holds as 0. The
            # cursor and the end stay i32 all the same: the loop runs only for
            # a positive length, and after k of len steps the two differ by
            # (len - k) * stride, which is below 2**32 and zero only at k = len.
            data, length = fields
            stride = self.layout(ty.elem).size
            cursor, end = self.local(Ty("u32")), self.local(Ty("u32"))
            code = OP["block"] + BLOCK_VOID + local_get(length) + OP["i64.eqz"] + OP["br_if"] + uleb(0)
            code += local_get(data) + local_tee(cursor) + local_get(length) + OP["i32.wrap_i64"]
            if stride != 1:
                code += const(stride, "i32") + OP["i32.mul"]
            code += OP["i32.add"] + local_set(end)
            code += wasm_byte_count.count_prefix(self, n, cursor, end, length)
            code += OP["loop"] + BLOCK_VOID
            address = local_get(cursor)
            step = (local_get(cursor) + const(stride, "i32") + OP["i32.add"] + local_tee(cursor)
                    + local_get(end) + OP["i32.ne"] + OP["br_if"] + uleb(0))

        label = n.attrs.get("label")
        self.labels.extend([("break", label), None])
        # Only a continue needs a target before the step.
        latched = continues_loop(n.attrs["body"], label)
        if latched:
            code += OP["block"] + BLOCK_VOID
            self.labels.append(("continue", label))
        previous = self.env.copy()
        if by_address:
            part, pointer = self.capture(address, Ty("u32")); code += part
            self.env[n.value] = local_get(pointer)
        elif self.can_promote(n, ty.elem):
            part, slot = self.capture(self.read(address, ty.elem), ty.elem)
            code += part
            self.env[n.value] = slot
        else:
            slot = self.slot(ty.elem)
            code += self.write(slot, self.read(address, ty.elem), ty.elem)
            self.env[n.value] = slot
        code += self.repeated_block(n.attrs["body"])
        self.env = previous
        if latched:
            self.labels.pop()
            code += OP["end"]
        self.labels.pop(); self.labels.pop()
        return code + step + OP["end"] + OP["end"]


def bytes_equality_code():
    """Compare n bytes at p and q, with scratch local 3 for the tail offset."""
    p, q, n, tail = (local_get(i) for i in range(4))

    def compare(load_op, cmp_op):
        load = memory_op(load_op)
        return p + load + q + load + OP[cmp_op]

    def differ(load_op, ne):
        return (compare(load_op, ne) + OP["if"] + BLOCK_VOID
                + const(0, "i32") + OP["return"] + OP["end"])

    def last(width, load_op, eq):
        # The first and last words cover a short tail. Keep the final word's
        # offset on the stack for p and save it for q with the same tee.
        offset = n + const(width, "i64") + OP["i64.sub"] + OP["i32.wrap_i64"]
        read = OP["i32.add"] + memory_op(load_op)
        return p + offset + local_tee(3) + read + q + tail + read + OP[eq] + OP["return"]

    code = n + const(8, "i64") + OP["i64.ge_u"] + OP["if"] + BLOCK_VOID
    # Eight bytes need just one comparison. For 9..16 the first and
    # last words cover the whole key without advancing either pointer.
    code += n + const(8, "i64") + OP["i64.eq"] + OP["if"] + BLOCK_VOID
    code += compare("i64.load", "i64.eq") + OP["return"] + OP["end"]
    code += OP["loop"] + BLOCK_VOID
    code += differ("i64.load", "i64.ne")
    code += n + const(16, "i64") + OP["i64.le_u"] + OP["if"] + BLOCK_VOID
    code += last(8, "i64.load", "i64.eq") + OP["end"]
    # Only longer inputs reach the back edge. Subtracting eight leaves
    # at least nine, so the final word never starts before the cursor.
    code += (p + const(8, "i32") + OP["i32.add"] + local_set(0)
             + q + const(8, "i32") + OP["i32.add"] + local_set(1)
             + n + const(8, "i64") + OP["i64.sub"] + local_set(2))
    code += OP["br"] + uleb(0) + OP["end"] + OP["end"]
    for width, load_op in ((4, "i32.load"), (2, "i32.load16_u")):
        code += n + const(width, "i64") + OP["i64.ge_u"] + OP["if"] + BLOCK_VOID
        code += differ(load_op, "i32.ne") + last(width, load_op, "i32.eq") + OP["end"]
    code += n + OP["i64.eqz"] + OP["if"] + BLOCK_VOID + const(1, "i32") + OP["return"] + OP["end"]
    return code + compare("i32.load8_u", "i32.eq")


def equality_helper(backend, left, right, node):
    """Structural equality; no padding or inactive enum payload bytes are read."""
    locals_ = []
    def new(w):
        index = 2 + len(locals_); locals_.append(w); return index
    def layout(ty): return backend.layouts.layout(ty, "wasm32")
    def compare(tya, tyb, a, b):
        if is_aggregate(tya):
            return a + b + call(backend.equality(tya, tyb, node))
        # Scalar equality has no checks or side effects: its numeric helper is
        # exactly local.get 0, local.get 1, <value-type>.eq. Keep typed loads
        # (including byte/bool extension) and emit that operation here instead
        # of calling a helper for every element/field. In particular, floating
        # equality still treats signed zeros equally and NaNs as unequal.
        return a + backend.load(tya) + b + backend.load(tyb) + OP[value_type(tya) + ".eq"]
    result = new("i32")
    # Every shape below writes the result before reading it.
    code = b""
    if left.name in {"array", "slice", "buffer", "str"} and right.name in {"array", "slice", "buffer", "str"}:
        def length(i, ty):
            return const(ty.size, "i64") if ty.name == "array" else local_get(i) + load(Ty("usize"), layout(ty).offset("len"))
        def data(i, ty):
            return local_get(i) if ty.name == "array" else local_get(i) + memory_op("i32.load")
        length_slot, index = new("i64"), new("i64")
        code += length(0, left) + local_tee(length_slot)
        code += length(1, right) + OP["i64.eq"] + local_set(result)
        code += const(0, "i64") + local_set(index)
        code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
        code += local_get(result) + OP["i32.eqz"] + OP["br_if"] + uleb(1)
        code += local_get(index) + local_get(length_slot) + OP["i64.ge_u"] + OP["br_if"] + uleb(1)
        def element(i, ty):
            return (data(i, ty) + indexed_offset(local_get(index), 1 if ty.name == "str" else layout(ty.elem).size)
                    + OP["i32.add"])
        code += compare(Ty("u8") if left.name == "str" else left.elem,
                        Ty("u8") if right.name == "str" else right.elem,
                        element(0, left), element(1, right)) + local_set(result)
        code += local_get(index) + const(1, "i64") + OP["i64.add"] + local_set(index)
        code += OP["br"] + uleb(0) + OP["end"] + OP["end"]
    elif left.name == "error" and left != right:
        # Element-wise equality can compare []E!T to []T without fabricating a
        # differently laid-out view: the RHS denotes an implicit success value.
        code += local_get(0) + load(Ty("i32"), layout(left).offset("failed")) + OP["i32.eqz"] + local_set(result)
        code += local_get(result) + OP["if"] + BLOCK_VOID
        code += compare(left.elem, right, add_offset(local_get(0), layout(left).offset("value")), local_get(1)) + local_set(result)
        code += OP["end"]
    elif left.name == "error":
        failed = layout(left).offset("failed")
        code += local_get(0) + load(Ty("i32"), failed) + local_get(1) + load(Ty("i32"), failed) + OP["i32.eq"] + local_set(result)
        code += local_get(result) + OP["if"] + BLOCK_VOID
        code += local_get(0) + load(Ty("i32"), failed) + OP["if"] + BLOCK_VOID
        if result_carries_data(backend.ir.records, left):
            words = [new("i64"), new("i64")]
            for side, word in enumerate(words):
                code += wasm_error_data.load_word(backend, left.size, local_get(side), layout(left)) + local_set(word)
            code += wasm_error_data.equal(backend, left.size, local_get(0) + load(Ty("i32"), failed), *map(local_get, words)) + local_set(result)
        if left.elem != VOID:
            code += OP["else"]
            offset = layout(left).offset("value")
            code += compare(left.elem, right.elem, add_offset(local_get(0), offset), add_offset(local_get(1), offset)) + local_set(result)
        code += OP["end"] + OP["end"]
    else:
        record = backend.ir.records[left.name]
        if record.kind == "enum":
            code += local_get(0) + load(Ty("u32")) + local_get(1) + load(Ty("u32")) + OP["i32.eq"] + local_set(result)
            for tag, variant in enumerate(() if niche_tag(record) else record.children, 1):
                ty = variant.attrs["type"]
                if ty == VOID: continue
                code += local_get(result) + OP["if"] + BLOCK_VOID
                code += local_get(0) + load(Ty("u32")) + const(tag, "i32") + OP["i32.eq"] + OP["if"] + BLOCK_VOID
                offset = layout(left).offset("payload", "v_" + str(tag))
                code += compare(ty, ty, add_offset(local_get(0), offset), add_offset(local_get(1), offset)) + local_set(result)
                code += OP["end"] + OP["end"]
        else:
            code += const(1, "i32") + local_set(result)
            for field in record.children:
                ty = field.attrs["type"]
                offset = layout(left).offset("f_" + field.value)
                code += local_get(result) + OP["if"] + BLOCK_VOID
                code += compare(ty, ty, add_offset(local_get(0), offset), add_offset(local_get(1), offset)) + local_set(result)
                code += OP["end"]
    return tuple(locals_), code + local_get(result)


def error_main_wrapper(backend, main, *, report_errors=True):
    """Unwind guest frames and capture static output pointers before host calls.

    The wrapper owns one return slot. It resets the stack before entering main
    and releases its slot before env.write reports the captured error.
    String bytes are immutable static data above STACK_TOP, not frame storage.
    """
    ty = main.attrs["return"]
    layout = backend.layouts.layout(ty, "wasm32")
    address = STACK_TOP - align(layout.size)
    if address < STACK_BOTTOM:
        backend.fail(main, "main error result exceeds the bounded stack")
    code = const(address, "i32") + global_set(backend.stack_global)
    code += const(address, "i32") + call(backend.functions["main"])
    if not report_errors:
        code += const(STACK_TOP, "i32") + global_set(backend.stack_global)
        code += const(address, "i32") + load(Ty("i32"), layout.offset("failed"))
        code += OP["if"] + VALTYPE["i32"] + const(1, "i32") + OP["else"]
        if ty.elem != VOID:
            code += const(address, "i32") + load(Ty("i32"), layout.offset("value"))
        else:
            code += const(0, "i32")
        return (), code + OP["end"]
    # Local 0: failed, 1: message pointer, 2: message byte length, 3: exit code.
    code += const(address, "i32") + load(Ty("i32"), layout.offset("failed")) + local_set(0)
    if ty.elem != VOID:
        code += const(address, "i32") + load(Ty("i32"), layout.offset("value")) + local_set(3)
    code += const(STACK_TOP, "i32") + global_set(backend.stack_global)
    code += local_get(0) + OP["if"] + VALTYPE["i32"]
    # The code selects one static message; nothing is stored in the result.
    for number, message in enumerate(error_messages(backend.ir.records, ty), 1):
        data, length = backend.intern_string(message, main)
        code += local_get(0) + const(number, "i32") + OP["i32.eq"] + OP["if"] + BLOCK_VOID
        code += const(data, "i32") + local_set(1) + const(length, "i32") + local_set(2) + OP["end"]
    code += local_get(1) + local_get(2) + call(backend.write_import)
    newline, length = backend.intern_string("\n", main)
    code += const(newline, "i32") + const(length, "i32") + call(backend.write_import)
    code += const(1, "i32") + OP["else"] + local_get(3) + OP["end"]
    return ("i32", "i32", "i32", "i32"), code
