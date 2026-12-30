"""Recognize the bundled copy loops after their ordinary typed range check."""
import re

from crank_lang.frontend.frontend import Ty, VOID, core_module_path
from crank_lang.frontend.generic_data import valid_vector_shape


def _form(node):
    """Match only the simple expressions and counted loop in the two helpers."""
    if node.attrs.get("else"): return None
    return (node.kind, node.value, *map(_form, node.children), *map(_form, node.attrs.get("body", ())))


def transfer(fn, ir):
    """Return the number of lanes and direction, or decline the specialization."""
    if not fn.attrs.get("core_module") or not fn.attrs.get("specialization_identity"):
        return None
    match = re.fullmatch(r"(m[0-9]+)__(load|store)__ct_[0-9]+", fn.value)
    if not match or core_module_path(fn.token) != "simd_slice": return None
    module, operation = match.groups()
    store = operation == "store"
    params, result = fn.attrs["params"], fn.attrs["return"]
    if (len(fn.children) != 4 or len(params) != (3 if store else 2) or fn.attrs.get("using")
            or result.name != "error" or result.size != Ty(module + "__Error")
            or (store and result.elem != VOID)
            or any(p.attrs.get("readonly") for p in params)
            or any(p.attrs["mutable"] != (store and i == 0) for i, p in enumerate(params))):
        return None
    error = ir.records.get(result.size.name)
    if (not error or core_module_path(error.token) != "simd_slice"
            or [v.value for v in error.children] != ["OutOfRange"]):
        return None
    vector = params[2].attrs["type"] if store else result.elem
    record = ir.records.get(vector.name)
    shape = record.attrs.get("simd_shape") if record else None
    if not shape or not valid_vector_shape(shape): return None
    if params[0].attrs["type"] != Ty("slice", shape.elem) or params[1].attrs["type"] != Ty("usize"):
        return None
    guard, bind, loop, end = fn.children
    # The original failure branch and its error conversion are emitted first.
    # Do not bypass additional statements or a transformed copy loop.
    if guard.kind != "if" or guard.attrs.get("else"): return None
    data, offset = ("name", params[0].value), ("name", params[1].value)
    width = ("cast", None, ("literal", shape.size))
    if _form(guard.children[0]) != ("prefix", "!", ("call", None, ("name", module + "__fits"),
                                                   ("member", "len", data), offset, width)):
        return None
    if bind.attrs.get("resolved") != Ty("array", shape.elem, shape.size): return None
    initial = ("name", params[2].value) if store else ("simd", "splat", ("index", None, data, offset))
    if _form(bind) != ("bind", "lanes", ("simd", "to_array", initial)): return None
    lanes, i = ("name", "lanes"), ("name", "i")
    slot = ("index", None, lanes, i)
    item = ("index", None, data, ("binary", "+", offset, i))
    copy = ("assign", "=", item, slot) if store else ("assign", "=", slot, item)
    if _form(loop) != ("if", None, ("literal", True), ("bind", "i", ("literal", 0 if store else 1)),
                       ("while", None, ("binary", "<", i, width), copy, ("assign", "+=", i, ("literal", 1)))):
        return None
    if _form(end) != (("return", None) if store else ("return", None, ("simd", "from_array", lanes))):
        return None
    return shape.size, store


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
