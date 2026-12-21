"""The one table of integer types: every list of integer types in the compiler reads it.

The module imports nothing from the compiler, so any part of it may read the
table. A place that needs fewer types derives a named subset from the rows and
says why; tests/test_integer_types.py rejects a list written out by hand.
"""


class IntegerType:
    """One row, never changed. A plain class: a NamedTuple costs every run of the compiler more to create."""
    __slots__ = ("name", "bits", "signed", "c_name", "public_c_name", "wasm_value", "wasm_load",
                 "wasm_store", "struct_code", "low", "high")

    def __init__(self, name, bits, signed, c_name, public_c_name, wasm_value, wasm_load, wasm_store, struct_code):
        self.name, self.bits, self.signed = name, bits, signed
        self.c_name = c_name                # spelling inside emitted C
        self.public_c_name = public_c_name  # spelling in the C header of an export or import
        self.wasm_value = wasm_value        # Wasm type of the value on the stack
        self.wasm_load, self.wasm_store = wasm_load, wasm_store
        self.struct_code = struct_code      # format character of Python's struct module
        self.low = -(1 << (bits - 1)) if signed else 0  # inclusive
        self.high = (1 << (bits - signed)) - 1


# The order of the rows is the order of the scalars in module.layouts.json.
INTEGER_TYPES = {row.name: row for row in (
    IntegerType("i32", 32, True, "uni_i32", "int32_t", "i32", "i32.load", "i32.store", "i"),
    IntegerType("u32", 32, False, "uni_u32", "uint32_t", "i32", "i32.load", "i32.store", "I"),
    IntegerType("i64", 64, True, "uni_i64", "int64_t", "i64", "i64.load", "i64.store", "q"),
    IntegerType("u64", 64, False, "uni_u64", "uint64_t", "i64", "i64.load", "i64.store", "Q"),
    IntegerType("usize", 64, False, "uni_usize", "uint64_t", "i64", "i64.load", "i64.store", "Q"),
    IntegerType("u8", 8, False, "uni_u8", "uint8_t", "i32", "i32.load8_u", "i32.store8", "B"),
    IntegerType("i8", 8, True, "uni_i8", "int8_t", "i32", "i32.load8_s", "i32.store8", "b"),
    IntegerType("i16", 16, True, "uni_i16", "int16_t", "i32", "i32.load16_s", "i32.store16", "h"),
    IntegerType("u16", 16, False, "uni_u16", "uint16_t", "i32", "i32.load16_u", "i32.store16", "H"),
)}

LANGUAGE_INTEGERS = frozenset(INTEGER_TYPES)
# Inclusive (low, high) of each type.
INTEGER_RANGES = {row.name: (row.low, row.high) for row in INTEGER_TYPES.values()}
UNSIGNED_INTEGERS = frozenset(row.name for row in INTEGER_TYPES.values() if not row.signed)
# The types whose name states the width, the same on every machine.
FIXED_WIDTH_INTEGERS = frozenset(INTEGER_TYPES) - {"usize"}
# The WIT name of each type: s or u and the width; usize is 64 bits wide in a Wasm export (HOST-ABI.md).
WIT_INTEGERS = {row.name: ("s" if row.signed else "u") + str(row.bits) for row in INTEGER_TYPES.values()}


def fixed_width(bits, signed):
    """The fixed-width type of that width and sign."""
    return next(name for name in FIXED_WIDTH_INTEGERS if (INTEGER_TYPES[name].bits, INTEGER_TYPES[name].signed) == (bits, signed))
