"""Error enums whose variants carry data (SPEC "Errors that carry data").

A variant with named fields has a record for its payload, as in any enum, so
constructors, patterns, copies and == are those of enums. What is special is the
way of the data beside the code of a failed result: there the fields of the
variant are packed into one word of 32 or 64 bits, in declaration order from the
low bits up, without padding. The backends read the packing from here.
"""
from crank_lang.frontend.frontend import RAW_POINTER_TYPES, TYPES, Diagnostic, Ty, VOID
from crank_lang.integer_types import INTEGER_TYPES, fixed_width

_KNOWN = TYPES | RAW_POINTER_TYPES | {"CFn"}
LIMIT = 8  # bytes of one variant; the limit of the first step, not of the language
ENUM_SIZE = 4  # an enum without payload travels as its tag
_SIZES = {**{name: row.bits // 8 for name, row in INTEGER_TYPES.items()}, "bool": 1, "f32": 4, "f64": 8}


def field_size(records, ty):
    """The bytes a field takes, or None for a type that an error cannot carry."""
    if ty != Ty(ty.name): return None
    if ty.name in _SIZES: return _SIZES[ty.name]
    declaration = records.get(ty.name)
    if declaration is None or declaration.kind != "enum": return None
    return ENUM_SIZE if all(v.attrs.get("type") == VOID for v in declaration.children) else None


def check_declaration(checker, enum):
    """Report the fields of an error enum that an error cannot carry, each where it is declared."""
    for variant in enum.children:
        payload = variant.attrs.get("type", VOID)
        if payload == VOID or "origin" in variant.attrs: continue  # an included variant is reported in its own enum
        size, refused, sizes = 0, False, []
        for field in checker.records[payload.name].children:
            ty = field.attrs["type"]
            found = field_size(checker.records, ty)
            if found is None:
                refused = True
                if ty.name not in checker.records and ty.name not in _KNOWN and ty.elem is None:
                    continue  # E102: unknown
                checker.diagnostics.append(Diagnostic(
                    "E310", f"An error cannot carry {field.value} of type {checker.type_name(ty)}", field.token,
                    "A field of an error variant is an integer, a float, a bool or an enum without payload. "
                    "Keep anything else in a record that the caller passes as mut."))
            else:
                size += found
                sizes.append((field, found))
        if not refused and size > LIMIT:
            checker.diagnostics.append(Diagnostic(
                "E310", f"The fields of {variant.value} take {size} bytes; an error carries at most {LIMIT} for now", variant.token,
                too_large_hint(checker, variant, sizes, size)))


# The 8-byte integers and the 4-byte type that holds a position or count of the usual size.
_NARROWER = {row.name: fixed_width(32, row.signed) for row in INTEGER_TYPES.values() if row.bits == 64}


def too_large_hint(checker, variant, sizes, size):
    """The help for a variant over LIMIT: what each field takes, and the fields to narrow when that alone makes it fit."""
    parts = [f"{field.value}: {checker.type_name(field.attrs['type'])} ({found} byte{'s' if found != 1 else ''})"
             for field, found in sizes]
    hint = f"{variant.value} carries {' + '.join(parts)}. "
    wide = [field for field, _ in sizes if field.attrs["type"].name in _NARROWER]
    after = size - 4 * len(wide)
    if wide and after <= LIMIT:
        names = [field.value for field in wide]
        listed = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
        targets = sorted({_NARROWER[field.attrs["type"].name] for field in wide})
        hint += (f"Write {listed} as {' or '.join(targets)} where the values fit, and the variant takes {after} bytes. "
                 "Otherwise keep")
    else: hint += "Keep"
    return hint + " the larger details in a record that the caller passes as mut."


def carries_data(records, ty):
    """Whether ty is an error enum with a variant that has fields."""
    enum = records.get(ty.name) if isinstance(ty, Ty) and ty.elem is None else None
    return (enum is not None and bool(enum.attrs.get("error_enum"))
            and any(v.attrs.get("type", VOID) != VOID for v in enum.children))


def result_carries_data(records, ty):
    """Whether ty is an E!T whose E carries data."""
    return ty.name == "error" and isinstance(ty.size, Ty) and carries_data(records, ty.size)


def packed_fields(records, payload):
    """(name, type, first bit, bits) of each field of a variant's payload in the word."""
    fields, bit = [], 0
    for field in records[payload.name].children:
        bits = 8 * field_size(records, field.attrs["type"])
        fields.append((field.value, field.attrs["type"], bit, bits))
        bit += bits
    return tuple(fields)


def word_type(records, enum):
    """The type of the word that holds the data of any variant of an error enum: u32 or u64."""
    sizes = [sum(field_size(records, f.attrs["type"]) for f in records[v.attrs["type"].name].children)
             for v in records[enum.name].children if v.attrs["type"] != VOID]
    return Ty("u32") if max(sizes) <= 4 else Ty("u64")
