"""Prove the bundled SIMD slice check and transfer before replacing either."""
import re

from crank_lang.frontend.frontend import BOOL, Ty, VOID, core_module_path
from crank_lang.frontend.generic_data import valid_vector_shape


def _form(node):
    """Match only the simple expressions and counted loop in the two helpers."""
    if node.attrs.get("else"): return None
    return (node.kind, node.value, *map(_form, node.children), *map(_form, node.attrs.get("body", ())))


def _fits(fn):
    """Match the two comparisons in order, including their operand positions."""
    if (not fn or not fn.attrs.get("core_module") or core_module_path(fn.token) != "simd_slice"
            or fn.attrs.get("using") or fn.attrs["return"] != BOOL or len(fn.children) != 1):
        return False
    params = fn.attrs["params"]
    if len(params) != 3 or any(p.attrs["type"] != Ty("usize") or p.attrs["mutable"]
                               or p.attrs.get("readonly") for p in params):
        return False
    length, offset, width = (("name", p.value) for p in params)
    return _form(fn.children[0]) == ("return", None, ("binary", "and",
            ("binary", "<=", offset, length), ("binary", "<=", width, ("binary", "-", length, offset))))


def _rejects_out_of_range(guard, result):
    """The failed check must return only the sole error, without a conversion."""
    body = guard.attrs.get("body", ())
    if len(body) != 1 or _form(body[0]) != ("return", None, ("call", None, ("name", "fail"), ("variant", None))):
        return False
    call = body[0].children[0]
    variant = call.children[1]
    return (call.attrs.get("callee") == "fail" and not call.attrs.get("indirect")
            and call.attrs.get("resolved") == result and "error_code" not in call.attrs
            and "error_runs" not in call.attrs and variant.attrs.get("resolved") == result.size
            and variant.attrs.get("tag") == 1)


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
    if (guard.kind != "if" or len(guard.children) != 1 or guard.attrs.get("else")
            or not _fits(ir.functions.get(module + "__fits")) or not _rejects_out_of_range(guard, result)):
        return None
    data, offset = ("name", params[0].value), ("name", params[1].value)
    width = ("cast", None, ("literal", shape.size))
    if _form(guard.children[0]) != ("prefix", "!", ("call", None, ("name", module + "__fits"),
                                                   ("member", "len", data), offset, width)):
        return None
    predicate = guard.children[0].children[0]
    if predicate.attrs.get("indirect") or predicate.attrs.get("callee") != module + "__fits":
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
