"""Emit a native transfer for the checked core:simd_slice copy plan."""
from crank_lang.backends.shared.simd_slice import transfer


def emit_copy(backend, params, plan):
    """Only copy after the guard. Use the ordinary scalar path for every other case."""
    size, store = plan
    data, offset, *rest = [backend.env[p.value] for p in params]
    backend._native_vectors_emitted = True
    backend.line("#if defined(__clang__) && !defined(__wasm__)")
    # Keep the proof local even if the implementation of fits changes. Short-circuit
    # before subtracting and form the address only inside the successful path.
    backend.line(f"if ({offset} <= {data}.len && {size}ULL <= {data}.len - {offset}) {{")
    backend.indent += 1
    ty = backend.ctype(backend.return_type)
    result = backend.temporary(backend.return_type, f"({ty}){{0}}", track=False)
    # A store reads its by-value parameter, never the original (possibly
    # overlapping) source. A load writes a new result with a zero error tag.
    lanes = (rest[0] if store else result + ".value") + ".f_lanes"
    pointer = f"({data}.data + {offset})"
    dst, src = (pointer, "&" + lanes) if store else ("&" + lanes, pointer)
    backend.line(f"__builtin_memcpy({dst}, {src}, sizeof {lanes});")
    backend.leave_function(result)
    backend.indent -= 1
    backend.line("}")
    backend.line("#endif")
