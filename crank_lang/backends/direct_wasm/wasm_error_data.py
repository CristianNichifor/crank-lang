"""The data of an error enum in Direct Wasm.

The word that crank_lang/frontend/error_data.py lays out travels as an i64:
in a local while the failure leaves a function, in the i64 result global from an
internal-result function to its caller, and beside the value in a stored E!T.
The enum value itself has the form of any enum with payloads.
"""
from crank_lang.backends.direct_wasm.wasm_abi import value_type
from crank_lang.backends.direct_wasm.wasm_binary import OP, BLOCK_VOID, VALTYPE, const, local_get
from crank_lang.frontend.error_data import packed_fields, word_type
from crank_lang.frontend.frontend import Ty, VOID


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


def packed(backend, enum, address, tag=None):
    """The i64 word of the error enum value at address; tag is the variant when it is known."""
    from crank_lang.backends.direct_wasm.direct_wasm_memory import load
    records, layout = backend.ir.records, backend.layouts.layout(enum, "wasm32")

    def of(at, payload):
        return packed_values(backend, payload, {
            name: address + load(Ty("u32") if ty.name in records else ty, layout.offset("payload", f"v_{at}", "f_" + name))
            for name, ty, _, _ in packed_fields(records, payload)})

    variants = _variants(records, enum)
    if tag is not None: return next((of(at, payload) for at, payload in variants if at == tag), const(0, "i64"))
    code = const(0, "i64")
    for at, payload in reversed(variants):
        code = (address + load(Ty("u32")) + const(at, "i32") + OP["i32.eq"] + OP["if"] + VALTYPE["i64"]
                + of(at, payload) + OP["else"] + code + OP["end"])
    return code


def unpack(backend, enum, destination, tag, word):
    """Fill the zeroed error enum at destination from its tag and i64 word, each code that is read more than once."""
    from crank_lang.backends.direct_wasm.direct_wasm_memory import store
    records, layout = backend.ir.records, backend.layouts.layout(enum, "wasm32")
    code = destination + tag + store(Ty("u32"))
    for at, payload in _variants(records, enum):
        code += tag + const(at, "i32") + OP["i32.eq"] + OP["if"] + BLOCK_VOID
        for name, ty, bit, bits in packed_fields(records, payload):
            stored = Ty("u32") if ty.name in records else ty
            part = word + (const(bit, "i64") + OP["i64.shr_u"] if bit else b"")
            if ty.name in {"f32", "f64"}:
                part += (OP["i32.wrap_i64"] if bits == 32 else b"") + OP[f"{ty.name}.reinterpret_i{bits}"]
            elif value_type(stored) == "i32": part += OP["i32.wrap_i64"]
            code += destination + part + store(stored, layout.offset("payload", f"v_{at}", "f_" + name))
        code += OP["end"]
    return code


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
