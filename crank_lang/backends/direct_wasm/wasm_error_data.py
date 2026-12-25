"""The data of an error enum in Direct Wasm.

The word that crank_lang/frontend/error_data.py lays out travels as an i64:
in a local while the failure leaves a function, in the i64 result global from an
internal-result function to its caller, and beside the value in a stored E!T.
The enum value itself has the form of any enum with payloads.

Packing and unpacking a value whose variant is not known has a case for each
variant with data. Where the module is smaller for it, all places of one enum
call one function for that; Clang does as well with the C text of each place.
"""
from collections import Counter

from crank_lang.backends.direct_wasm.wasm_abi import value_type
from crank_lang.backends.direct_wasm.wasm_binary import OP, BLOCK_VOID, VALTYPE, call, const, local_get, memory_op, uleb
from crank_lang.frontend.error_data import packed_fields, word_type
from crank_lang.frontend.frontend import Ty, VOID

CALL_BYTES = 3  # call with an index of two bytes
FUNCTION_BYTES = 5  # a function beside its code: its type, its size, no locals and the end


def _variants(records, enum):
    return [(tag, v.attrs["type"]) for tag, v in enumerate(records[enum.name].children, 1) if v.attrs["type"] != VOID]


def load_word(backend, enum, address, layout):
    """The word of a failed result stored at address, as an i64."""
    from crank_lang.backends.direct_wasm.direct_wasm_memory import load
    word = word_type(backend.ir.records, enum)
    return address + load(word, layout.offset("data")) + (OP["i64.extend_i32_u"] if word.name == "u32" else b"")


def store_word(backend, enum, address, layout, word):
    """Store the i64 word into the failed result at address."""
    from crank_lang.backends.direct_wasm.direct_wasm_memory import store
    ty = word_type(backend.ir.records, enum)
    return address + word + (OP["i32.wrap_i64"] if ty.name == "u32" else b"") + store(ty, layout.offset("data"))


def packed_values(backend, payload, values):
    """The i64 word of a variant with this payload type, from the code of each field by name; an enum gives its tag."""
    records, code = backend.ir.records, b""
    for name, ty, bit, bits in packed_fields(records, payload):
        part = values[name]
        if ty.name in {"f32", "f64"}: part += OP[f"i{bits}.reinterpret_{ty.name}"]
        if bits < 64: part += OP["i64.extend_i32_u"]
        if bits < 32: part += const(2 ** bits - 1, "i64") + OP["i64.and"]
        if bit: part += const(bit, "i64") + OP["i64.shl"]
        code += part + (OP["i64.or"] if code else b"")
    return code or const(0, "i64")


def _whole(layout, at, fields):
    """(offset, bits) of the memory that holds exactly the word of variant at, or None when its fields lie otherwise."""
    offsets, bits = [layout.offset("payload", f"v_{at}", "f_" + name) for name, _, _, _ in fields], sum(f[3] for f in fields)
    fits = bits in {8, 16, 32, 64} and all(offset == offsets[0] + f[2] // 8 for offset, f in zip(offsets, fields))
    return (offsets[0], bits) if fits else None


def _runs(parts):
    """[first tag, last tag, code] for each run of variants with the same code: variants that lie alike are handled as one."""
    runs = []
    for at, code in parts:
        if runs and runs[-1][1:] == [at - 1, code]: runs[-1][1] = at
        else: runs.append([at, at, code])
    return runs


def _within(tag, first, last):
    """The i32 test whether the code tag is in first..=last."""
    if first == last: return tag + const(first, "i32") + OP["i32.eq"]
    return tag + const(first, "i32") + OP["i32.sub"] + const(last - first, "i32") + OP["i32.le_u"]


def _table(tag, parts, other):
    """The body of a function that runs the code of its (tag, code) part, or other: one jump, whatever the variant."""
    codes = list(dict.fromkeys(code for _, code in parts))
    labels = {at: codes.index(code) for at, code in parts}
    count = max(labels) + 1
    body = (OP["block"] + BLOCK_VOID) * (len(codes) + 1) + tag + OP["br_table"] + uleb(count)
    body += b"".join(uleb(labels.get(at, len(codes))) for at in range(count + 1))
    return body + b"".join(OP["end"] + code + OP["return"] for code in codes) + OP["end"] + other


def _pack(backend, enum, address, tag=None, shared=False):
    """The i64 word of the error enum value at address: code to stand in place, or the body of the shared function."""
    from crank_lang.backends.direct_wasm.direct_wasm_memory import load
    records, layout = backend.ir.records, backend.layouts.layout(enum, "wasm32")

    def of(at, payload):
        fields = packed_fields(records, payload)
        whole = _whole(layout, at, fields)
        if whole:
            offset, bits = whole
            return address + memory_op("i64.load" + (f"{bits}_u" if bits < 64 else ""), offset=offset)
        return packed_values(backend, payload, {
            name: address + load(Ty("u32") if ty.name in records else ty, layout.offset("payload", f"v_{at}", "f_" + name))
            for name, ty, _, _ in fields})

    variants = _variants(records, enum)
    if tag is not None: return next((of(at, payload) for at, payload in variants if at == tag), const(0, "i64"))
    code, parts = const(0, "i64"), [(at, of(at, payload)) for at, payload in variants]
    if shared: return _table(address + load(Ty("u32")), parts, code)
    for first, last, part in reversed(_runs(parts)):
        code = _within(address + load(Ty("u32")), first, last) + OP["if"] + VALTYPE["i64"] + part + OP["else"] + code + OP["end"]
    return code


def _unpack(backend, enum, destination, tag, word, shared=False):
    """Fill the zeroed error enum at destination: code to stand in place, or the body of the shared function.

    That function stores fields that lie as in the word with one store. In place each field has a store of its
    own, which leaves a frame slot open to become locals."""
    from crank_lang.backends.direct_wasm.direct_wasm_memory import store
    records, layout = backend.ir.records, backend.layouts.layout(enum, "wasm32")

    def of(at, payload):
        fields, code = packed_fields(records, payload), b""
        found = _whole(layout, at, fields) if shared else None
        if found:
            offset, bits = found
            return destination + word + memory_op("i64.store" + (str(bits) if bits < 64 else ""), offset=offset)
        for name, ty, bit, bits in fields:
            stored = Ty("u32") if ty.name in records else ty
            part = word + (const(bit, "i64") + OP["i64.shr_u"] if bit else b"")
            if ty.name in {"f32", "f64"}:
                part += (OP["i32.wrap_i64"] if bits == 32 else b"") + OP[f"{ty.name}.reinterpret_i{bits}"]
            elif value_type(stored) == "i32": part += OP["i32.wrap_i64"]
            code += destination + part + store(stored, layout.offset("payload", f"v_{at}", "f_" + name))
        return code

    code, parts = destination + tag + store(Ty("u32")), [(at, of(at, payload)) for at, payload in _variants(records, enum)]
    if shared: return code + _table(tag, parts, b"")
    for first, last, part in _runs(parts):
        code += _within(tag, first, last) + OP["if"] + BLOCK_VOID + part + OP["end"]
    return code


def _sites(backend):
    """How often the program packs ("fail") and unpacks ("enum_take") an error enum whose variant is not known there."""
    if backend.error_data_sites is None:
        from crank_lang.ir.pass_verify import nodes
        found = backend.error_data_sites = Counter()
        for fn in backend.ir.functions.values():
            for node in nodes(fn.children):
                if node.kind == "enum_take" and node.attrs["tag"] == "error":
                    found["enum_take", node.children[0].attrs["resolved"].size] += 1
                elif node.kind == "call" and backend.ir.call_parts(node)[0] == "fail":
                    value = backend.ir.call_parts(node)[1][0]
                    if value.kind != "variant": found["fail", value.attrs["resolved"]] += 1
    return backend.error_data_sites


def _shared(backend, kind, enum, inline, arguments, params, result, body):
    """The code of one pack or unpack: inline, or a call of the function that all of them share when that is smaller."""
    key, sites = ("error_data", kind, enum), _sites(backend)[kind, enum]
    if key not in backend.helpers:
        inline = inline()
        if sites < 2: return inline
        body = body()
        if sites * len(inline) <= sites * (len(arguments) + CALL_BYTES) + len(body) + FUNCTION_BYTES: return inline
        backend.helpers[key] = backend.module.declare_function(params, result)
        backend.module.define_function(backend.helpers[key], (), body)
    return arguments + call(backend.helpers[key])


def unused(backend, bodies):
    """The shared functions that none of these bodies calls: the functions that did are not part of the module."""
    from crank_lang.backends.direct_wasm.wasm_code import CALL, decode_structure
    left = {index for key, index in backend.helpers.items() if key[0] == "error_data"}
    for code in bodies if left else ():
        left.difference_update(immediate for op, immediate, _ in decode_structure(code) if op == CALL)
    return left


def packed(backend, enum, address, tag=None):
    """The i64 word of the error enum value at address; tag is the variant when it is known."""
    if tag is not None: return _pack(backend, enum, address, tag)
    return _shared(backend, "fail", enum, lambda: _pack(backend, enum, address), address,
                   ("i32",), "i64", lambda: _pack(backend, enum, local_get(0), shared=True))


def unpack(backend, enum, destination, tag, word):
    """Fill the zeroed error enum at destination from its tag and i64 word, each code that is read more than once."""
    return _shared(backend, "enum_take", enum, lambda: _unpack(backend, enum, destination, tag, word), destination + tag + word,
                   ("i32", "i32", "i64"), None, lambda: _unpack(backend, enum, *map(local_get, range(3)), shared=True))


def equal(backend, enum, tag, left, right):
    """The i32 answer whether two words of one variant are equal; the i64 codes left and right are read more than once.

    An integer, a bool and an enum are equal when their bits are. A float compares as a number."""
    code = const(1, "i32")
    for at, payload in reversed(_variants(backend.ir.records, enum)):
        found = b""
        for _, ty, bit, bits in packed_fields(backend.ir.records, payload):
            def field(word):
                part = word + (const(bit, "i64") + OP["i64.shr_u"] if bit else b"")
                if ty.name in {"f32", "f64"}:
                    return part + (OP["i32.wrap_i64"] if bits == 32 else b"") + OP[f"{ty.name}.reinterpret_i{bits}"]
                return part + (const(2 ** bits - 1, "i64") + OP["i64.and"] if bits < 64 else b"")
            compared = OP[f"{ty.name}.eq"] if ty.name in {"f32", "f64"} else OP["i64.eq"]
            found += field(left) + field(right) + compared + (OP["i32.and"] if found else b"")
        code = (tag + const(at, "i32") + OP["i32.eq"] + OP["if"] + VALTYPE["i32"]
                + (found or const(1, "i32")) + OP["else"] + code + OP["end"])
    return code
