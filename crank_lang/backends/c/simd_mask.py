"""Pack native Clang byte comparison vectors in Crank lane order."""


def emit_byte_mask(backend, lanes):
    """Extract 16 bits from sixteen all-zero or all-one comparison lanes."""
    bits = backend.fresh("bits")
    backend.line("#if defined(__SSE2__) && __has_builtin(__builtin_ia32_pmovmskb128)")
    vector = backend.fresh("bytes")
    backend.line(f"typedef char {vector} __attribute__((ext_vector_type(16)));")
    backend.line(f"uni_u32 {bits} = (uni_u32)__builtin_ia32_pmovmskb128(({vector}){lanes});")
    backend.line("#elif defined(__AARCH64EL__) && defined(__ARM_NEON) && __has_builtin(__builtin_reduce_add)")
    # Zip lanes i and i+8 into the low and high byte of a halfword.
    # Each pair contributes two disjoint bits. Their sum fits in u16.
    pairs, words, flags = (backend.fresh(kind) for kind in ("pairs", "words", "flags"))
    indices = ", ".join(str(i) for j in range(8) for i in (j, j + 8))
    weights = ", ".join(f"0x{0x101 << i:04x}u" for i in range(8))
    backend.line(f"__typeof__({lanes}) {pairs} = __builtin_shufflevector({lanes}, {lanes}, {indices});")
    backend.line(f"typedef uni_u16 {vector} __attribute__((ext_vector_type(8)));")
    backend.line(f"{vector} {words};")
    backend.line(f"__builtin_memcpy(&{words}, &{pairs}, sizeof {words});")
    backend.line(f"__typeof__({words}) {flags} = {{{weights}}};")
    backend.line(f"uni_u32 {bits} = __builtin_reduce_add({words} & {flags});")
    backend.line("#else")
    fallback = " | ".join(f"(({lanes}[{i}] & 1u) << {i})" for i in range(16))
    backend.line(f"uni_u32 {bits} = {fallback};")
    backend.line("#endif")
    return bits
