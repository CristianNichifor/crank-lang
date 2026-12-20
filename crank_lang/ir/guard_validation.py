"""Check proposed range facts against the current typed nodes.

Nothing here rewrites a guard or a checked addition. A failed validation
leaves the emitter without that fact. The caller still checks which views
and bindings remain stable after evaluating the entire condition.
"""
import operator

from crank_lang.frontend.frontend import BOOL, Node, Ty
from crank_lang.integer_types import INTEGER_TYPES

_USIZE = Ty("usize")
_MAX = INTEGER_TYPES["usize"].high
_RELATIONS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge,
              "==": operator.eq, "!=": operator.ne}


def _node(item):
    return (type(item) is Node and type(item.attrs) is dict
            and type(item.children) in (list, tuple) and type(item.kind) is str)


def _typed(item, ty):
    return (_node(item) and type(item.attrs.get("resolved")) is Ty
            and item.attrs["resolved"] == ty)


def _forced(root, holds, item, truth):
    """Check that the branch forces this exact occurrence and polarity."""
    if root is item:
        return holds is truth
    pending = [(root, holds)]
    found = False
    for _ in range(64):
        if not pending:
            break
        node, value = pending.pop()
        if not _typed(node, BOOL):
            return False
        if node is item:
            found |= value is truth
        elif node.kind == "prefix" and node.value == "!":
            if len(node.children) != 1:
                return False
            pending.append((node.children[0], not value))
        elif node.kind == "binary" and node.value in ("and", "or"):
            if len(node.children) != 2:
                return False
            # Only these outcomes require both operands to have run.
            if (node.value == "and") == value:
                pending.extend((child, value) for child in node.children)
    return found and not pending


def valid_comparison(root, holds, item, truth, left, relation, right):
    """Prove equivalence for all three possible orderings of two usize values."""
    if (type(holds) is not bool or type(truth) is not bool
            or not _typed(item, BOOL) or item.kind != "binary" or len(item.children) != 2
            or type(item.value) is not str or item.value not in _RELATIONS
            or type(relation) is not str or relation not in ("<", "<=", "==", "!=")
            or not _typed(left, _USIZE) or not _typed(right, _USIZE)):
        return False
    for operand in (left, right):
        if operand.kind == "literal" and (operand.children or type(operand.value) is not int
                                          or not 0 <= operand.value <= _MAX):
            return False
    first, second = item.children
    if left is first and right is second:
        swapped = False
    elif left is second and right is first and relation in ("<", "<="):
        swapped = True
    else:
        return False
    original, proposed = _RELATIONS[item.value], _RELATIONS[relation]
    for a, b in ((0, 1), (0, 0), (1, 0)):
        result = proposed(b, a) if swapped else proposed(a, b)
        if result != (original(a, b) is truth):
            return False
    return _forced(root, holds, item, truth)


def _binding(item, key):
    return (type(key) is int and key >= 0 and _node(item) and item.kind == "name"
            and not item.children and type(item.attrs.get("binding")) is int
            and item.attrs["binding"] == key)


def valid_offset(item, key, amount):
    """Subtract the literal addends from the claim until one matching index remains."""
    if type(amount) is not int or not 0 <= amount <= _MAX:
        return False
    for depth in range(9):
        if not _typed(item, _USIZE):
            return False
        if item.kind == "name":
            return amount == 0 and _binding(item, key)
        if item.kind == "member":
            if (amount or type(key) is not tuple or len(key) != 2 or len(item.children) != 1
                    or type(key[1]) is not str or not key[1] or key[1] in ("len", "cap", "capacity")
                    or type(item.value) is not str or item.value != key[1] or not _binding(item.children[0], key[0])):
                return False
            record = item.children[0].attrs.get("resolved")
            return (type(record) is Ty and type(record.name) is str and record.name not in INTEGER_TYPES
                    and record.name not in ("slice", "array", "str", "buffer", "bool", "f32", "f64"))
        if depth == 8 or item.kind != "binary" or item.value != "+" or len(item.children) != 2:
            return False
        left, right = item.children
        if not _typed(left, _USIZE) or not _typed(right, _USIZE):
            return False
        literal, item = (left, right) if left.kind == "literal" else (right, left)
        if (literal.kind != "literal" or literal.children or type(literal.value) is not int
                or not 0 <= literal.value <= amount):
            return False
        amount -= literal.value
    return False
