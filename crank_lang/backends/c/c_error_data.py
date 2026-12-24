"""The data of an error enum in the C backend: its word, and how a failed call returns it.

A stored E!T whose E carries data is { failed; union { value; data; }; }, so the
text for .failed and .value is that of any result. data is the word that
crank_lang/frontend/error_data.py lays out, and the enum value itself has the
form of any enum with payloads.
"""
from crank_lang.frontend.error_data import packed_fields, word_type
from crank_lang.frontend.frontend import VOID

# Beside the macros of c_runtime.h for a result with a small value or none. The
# value register holds the data after a failure. The union passes either one
# without a test, so a success costs what it costs without data.
RUNTIME = """
#if !defined(__wasm__) && !defined(UNI_MSVC)
#define UNI_DRES(T) uni_ires
#define UNI_DPACK(T, x) __extension__ ({ T uni_r = (x); (uni_ires){uni_r.data, uni_r.failed}; })
#define UNI_DUNPACK(T, W, x) __extension__ ({ uni_ires uni_i = (x); \\
    UNI_ASSUME(uni_i.failed >> 32 == 0); \\
    (T){.failed = (uni_u32)uni_i.failed, .data = (W)uni_i.value}; })
#define UNI_DJOIN(r) UNI_CJOIN(r)
#else
/* Wasm returns the stored result through memory, as one with a 64-bit value. */
#define UNI_DRES(T) T
#define UNI_DPACK(T, x) (x)
#define UNI_DUNPACK(T, W, x) (x)
#define UNI_DJOIN(r) ((void)0)
#endif
"""


def _variants(backend, enum):
    return [(tag, v) for tag, v in enumerate(backend.ir.records[enum.name].children, 1) if v.attrs["type"] != VOID]


def packed(backend, value, enum, tag=None):
    """The C expression of the data word of an error enum value; tag is the variant when it is known."""
    records, word = backend.ir.records, backend.ctype(word_type(backend.ir.records, enum))
    def of(at, variant):
        parts = []
        for name, ty, bit, bits in packed_fields(records, variant.attrs["type"]):
            field = f"({value}).payload.v_{at}.f_{name}"
            if ty.name in records: field += ".tag"
            elif ty.name in {"f32", "f64"}:
                field = f"((union {{ {backend.ctype(ty)} number; uni_u{bits} bits; }}){{.number = {field}}}).bits"
            part = f"({word}){field}"
            if bits < 32 or bits == 32 and word != "uni_u32": part = f"({part} & {2 ** bits - 1}ULL)"
            parts.append(f"({part} << {bit})" if bit else part)
        return f"({word})({' | '.join(parts)})"
    text = f"({word})0"
    for at, variant in reversed(_variants(backend, enum)):
        if tag is None: text = f"(({value}).tag == {at} ? {of(at, variant)} : {text})"
        elif tag == at: text = of(at, variant)
    return text


def caught(backend, result, enum):
    """A temporary with the error enum value of a failed result at the place result."""
    found = backend.temporary(enum, f"({backend.ctype(enum)}){{.tag=({result}).failed}}", track=False)
    records, word = backend.ir.records, f"({result}).data"
    for at, variant in _variants(backend, enum):
        parts = []
        for name, ty, bit, bits in packed_fields(records, variant.attrs["type"]):
            part = f"({word} >> {bit})" if bit else word
            if ty.name in records: part = f"({backend.ctype(ty)}){{.tag=(uni_u32){part}}}"
            elif ty.name in {"f32", "f64"}:
                part = f"((union {{ uni_u{bits} bits; {backend.ctype(ty)} number; }}){{.bits = (uni_u{bits}){part}}}).number"
            elif ty.name == "bool": part = f"({part} & 1) != 0"
            else: part = f"({backend.ctype(ty)}){part}"
            parts.append(f".f_{name}={part}")
        payload = f"({backend.ctype(variant.attrs['type'])}){{{', '.join(parts)}}}"
        backend.line(f"if ({found}.tag == {at}) {found}.payload.v_{at} = {payload};")
    return found
