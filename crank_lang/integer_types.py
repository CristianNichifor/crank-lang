"""The one table of integer types: every list of integer types in the compiler reads it.

The module imports nothing from the compiler, so any part of it may read the
table. A place that needs fewer types derives a named subset from the rows and
says why; tests/test_integer_types.py rejects a list written out by hand.
"""


class IntegerType:
    """One row, never changed. A plain class: a NamedTuple costs every run of the compiler more to create."""
    __slots__ = ("name", "bits", "signed", "in_language", "c_name", "public_c_name", "wasm_value", "wasm_load",
                 "wasm_store", "struct_code", "low", "high")

    def __init__(self, name, bits, signed, in_language, c_name, public_c_name, wasm_value, wasm_load, wasm_store,
                 struct_code):
        self.name, self.bits, self.signed = name, bits, signed
        self.in_language = in_language      # False: only size_of, volatile access and C record fields know it
        self.c_name = c_name                # spelling inside emitted C
        self.public_c_name = public_c_name  # spelling in the C header of an export or import
        self.wasm_value = wasm_value        # Wasm type of the value on the stack
        self.wasm_load, self.wasm_store = wasm_load, wasm_store
        self.struct_code = struct_code      # format character of Python's struct module
        self.low = -(1 << (bits - 1)) if signed else 0  # inclusive
        self.high = (1 << (bits - signed)) - 1


# The order of the rows is the order of the scalars in module.layouts.json.
INTEGER_TYPES = {row.name: row for row in (
    IntegerType("i32", 32, True, True, "uni_i32", "int32_t", "i32", "i32.load", "i32.store", "i"),
    IntegerType("u32", 32, False, True, "uni_u32", "uint32_t", "i32", "i32.load", "i32.store", "I"),
    IntegerType("i64", 64, True, True, "uni_i64", "int64_t", "i64", "i64.load", "i64.store", "q"),
    IntegerType("u64", 64, False, True, "uni_u64", "uint64_t", "i64", "i64.load", "i64.store", "Q"),
    IntegerType("usize", 64, False, True, "uni_u64", "uint64_t", "i64", "i64.load", "i64.store", "Q"),
    IntegerType("u8", 8, False, True, "uni_u8", "uint8_t", "i32", "i32.load8_u", "i32.store8", "B"),
    IntegerType("i8", 8, True, False, "uni_i8", "int8_t", "i32", "i32.load8_s", "i32.store8", "b"),
    IntegerType("i16", 16, True, False, "uni_i16", "int16_t", "i32", "i32.load16_s", "i32.store16", "h"),
    IntegerType("u16", 16, False, False, "uni_u16", "uint16_t", "i32", "i32.load16_u", "i32.store16", "H"),
    IntegerType("isize", 64, True, False, "uni_i64", "int64_t", "i64", "i64.load", "i64.store", "q"),
)}

LANGUAGE_INTEGERS = frozenset(row.name for row in INTEGER_TYPES.values() if row.in_language)
# Inclusive (low, high) of each type a program can compute with.
INTEGER_RANGES = {row.name: (row.low, row.high) for row in INTEGER_TYPES.values() if row.in_language}
UNSIGNED_INTEGERS = frozenset(row.name for row in INTEGER_TYPES.values() if not row.signed)
# The types whose name states the width, the same on every machine: all but usize and isize.
FIXED_WIDTH_INTEGERS = frozenset(name for name in INTEGER_TYPES if not name.endswith("size"))
# Scalars that cross a C call. Narrow integers stay out because their C argument
# promotion is not part of the contract (SPEC.md "Native scalar C imports").
C_CALL_INTEGERS = frozenset(name for name in FIXED_WIDTH_INTEGERS if INTEGER_TYPES[name].bits >= 32)
