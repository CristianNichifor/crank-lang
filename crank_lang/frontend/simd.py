"""Compiler-known, copyable SIMD values and their first explicit operations."""
from crank_lang.frontend.frontend import BOOL, INTEGER_RANGES, Ty, Fault, type_operand
from crank_lang.semantics import affine

VECTOR = "@simd.Vector"
OPERATIONS = {
    "splat": 3, "from_array": 1, "to_array": 1, "extract": 2,
    "replace": 3, "wrapping_add": 2,
}


def shape_of(checker, ty):
    if ty.name == VECTOR:
        return ty
    declaration = checker.records.get(ty.name)
    return declaration.attrs.get("simd_shape") if declaration else None


def vector_type(checker, shape, node):
    # The concrete recheck already has generated declarations from lowering.
    for name, declaration in checker.records.items():
        if declaration.attrs.get("simd_shape") == shape:
            return Ty(name)
    ty = checker.resolve_data_type(shape, node)
    checker.valid_type(ty, node)
    return ty


def count_operand(checker, operand, code):
    try:
        value = affine.expression(operand, checker.integer_params)
    except Fault:
        checker.fail(code, "Expected a compile-time integer expression", operand)
    return value if value.terms else value.constant


def validate_lane(checker, shape, lane, node):
    if isinstance(lane, affine.Affine):
        if not lane.symbols <= checker.integer_params:
            checker.fail("E386", "Lane index must be a comptime usize", node)
    elif lane < 0 or isinstance(shape.size, int) and lane >= shape.size:
        checker.fail("E386", f"Lane index {lane} is outside {shape}", node)


def rewrite(node, operation, shape, children, lane=None):
    node.kind, node.value, node.children = "simd", operation, children
    node.attrs.pop("callee", None)
    node.attrs["simd_shape"] = shape
    if lane is not None:
        node.attrs["lane"] = lane


def verify_operands(checker, node, operation, shape, args, types):
    vector = vector_type(checker, shape, node)
    element, size = shape.elem, shape.size
    if operation == "from_array":
        checker.expect_type(Ty("array", element, size), types[0], args[0])
        return vector
    if operation == "splat":
        checker.expect_type(element, types[0], args[0])
        return vector
    if operation in {"extract", "replace"}:
        validate_lane(checker, shape, node.attrs["lane"], node)
        if operation == "replace":
            checker.expect_type(element, types[1], args[1])
    if operation in {"wrapping_add", "equal", "not_equal"}:
        if types[1] != vector:
            if shape_of(checker, types[1]):
                checker.fail("E388", "Vector operands must have the same shape", args[1])
            checker.fail("E103", f"Expected {shape}, found {types[1]}", args[1])
        if operation == "wrapping_add" and element.name not in INTEGER_RANGES and element.name not in checker.generics:
            checker.fail("E387", f"wrapping_add requires integer vector lanes, found {element}", node)
    checker.expect_type(vector, types[0], args[0])
    if operation == "to_array":
        return Ty("array", element, size)
    if operation == "extract":
        return element
    if operation in {"equal", "not_equal"}:
        return BOOL
    return vector


def check_call(checker, node, operation, args):
    if operation not in OPERATIONS:
        checker.fail("E204", f"Unknown SIMD operation {operation}", node)
    if len(args) != OPERATIONS[operation]:
        checker.fail("E108", f"simd.{operation} expects {OPERATIONS[operation]} arguments", node)
    lane = None
    if operation == "splat":
        element = type_operand(args[0])
        size = count_operand(checker, args[1], "E385")
        shape = Ty(VECTOR, element, size)
        children = [args[2]]
        types = [checker.typed_constant(args[2], element) or checker.value_expr(args[2])]
    else:
        first = checker.value_expr(args[0])
        if operation == "from_array":
            if first.name != "array":
                checker.fail("E103", "simd.from_array requires a fixed array", args[0])
            shape = Ty(VECTOR, first.elem, first.size)
        else:
            shape = shape_of(checker, first)
            if shape is None:
                checker.fail("E103", f"simd.{operation} requires a vector", args[0])
        children, types = [args[0]], [first]
        if operation in {"extract", "replace"}:
            lane = count_operand(checker, args[1], "E386")
        if operation == "replace":
            children.append(args[2])
            types.append(checker.typed_constant(args[2], shape.elem) or checker.value_expr(args[2]))
        if operation == "wrapping_add":
            children.append(args[1])
            types.append(checker.value_expr(args[1]))
    rewrite(node, operation, shape, children, lane)
    return verify_operands(checker, node, operation, shape, children, types)


def check_lowered(checker, node):
    shape = node.attrs["simd_shape"]
    types = []
    for index, arg in enumerate(node.children):
        expected = shape.elem if node.value == "splat" or node.value == "replace" and index == 1 else None
        types.append(checker.typed_constant(arg, expected) or checker.value_expr(arg))
    return verify_operands(checker, node, node.value, shape, node.children, types)


def check_binary(checker, node, left, right):
    left_shape, right_shape = shape_of(checker, left), shape_of(checker, right)
    if left_shape is None and right_shape is None:
        return None
    if node.value not in {"==", "!="}:
        checker.fail("E387", f"Operator {node.value} is unavailable for SIMD vectors", node)
    if left_shape is None or right_shape is None:
        checker.fail("E103", "Vector equality requires two vectors", node)
    if left_shape != right_shape:
        checker.fail("E388", "Vector operands must have the same shape", node)
    rewrite(node, "equal" if node.value == "==" else "not_equal", left_shape, node.children)
    return BOOL
