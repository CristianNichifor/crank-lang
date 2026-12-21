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


def _matches_index(item, key):
    if item.kind == "name":
        return _binding(item, key)
    if (item.kind != "member" or type(key) is not tuple or len(key) != 2 or len(item.children) != 1
            or type(key[1]) is not str or not key[1] or key[1] in ("len", "cap", "capacity")
            or type(item.value) is not str or item.value != key[1] or not _binding(item.children[0], key[0])):
        return False
    record = item.children[0].attrs.get("resolved")
    return (type(record) is Ty and type(record.name) is str and record.name not in INTEGER_TYPES
            and record.name not in ("slice", "array", "str", "buffer", "bool", "f32", "f64"))


def valid_offset(item, key, amount):
    """Match one binding and subtract every literal leaf from the claim.

    The guard evaluated each checked addition before reaching this point.
    The budget counts additions across both branches, regardless of depth.
    """
    if type(amount) is not int or not 0 <= amount <= _MAX:
        return False
    pending = [item]
    remaining = 8
    found = False
    while pending:
        node = pending.pop()
        if not _typed(node, _USIZE):
            return False
        if node.kind == "binary":
            if not remaining or node.value != "+" or len(node.children) != 2:
                return False
            remaining -= 1
            pending.extend(node.children)
        elif node.kind == "literal":
            if node.children or type(node.value) is not int or not 0 <= node.value <= amount:
                return False
            amount -= node.value
        elif found or not _matches_index(node, key):
            return False
        else:
            found = True
    return found and amount == 0


def _limit(fact):
    """Exclusive upper endpoint of a literal bound, including MAX + 1."""
    tag = fact[0]
    if (type(tag) is tuple and len(tag) == 2 and tag[0] == "limit"
            and type(tag[1]) is int and 0 < tag[1] <= _MAX + 1
            and len(fact) == 3 and type(fact[2]) is int and fact[2] == 0):
        return tag[1]
    return None


def _literal(item):
    return (_node(item) and item.kind == "literal" and not item.children
            and type(item.value) is int and 0 <= item.value <= _MAX)


def valid_array_index(index, size, proven, address_taken):
    """Reconstruct the maximum addressable element from the original access."""
    if type(size) is not int or not 0 < size <= _MAX:
        return False
    if _literal(index):
        return index.value <= size - 1
    if not _typed(index, _USIZE):
        return False
    base, extra = index, 0
    if index.kind == "binary":
        if index.value != "+" or len(index.children) != 2:
            return False
        base, delta = index.children
        if not (_typed(delta, _USIZE) and _literal(delta) and _typed(base, _USIZE)):
            return False
        extra = delta.value
    for fact in proven:
        limit = _limit(fact)
        if limit is None or not _matches_index(base, fact[1]):
            continue
        owner = fact[1] if base.kind == "name" else fact[1][0]
        if owner not in address_taken and limit - 1 <= size - 1 - extra:
            return True
    return False


def valid_step(statement, proven, volatile_view):
    """Recompute the largest possible result of a proposed unchecked +=.

    Fact liveness is supplied by the emitter. A sum fact has a second
    nonnegative index, so dropping it gives a conservative upper bound.
    """
    if not (_node(statement) and statement.kind == "assign" and statement.value == "+="
            and len(statement.children) == 2):
        return False
    target, delta = statement.children
    if not (_typed(target, _USIZE) and _typed(delta, _USIZE) and _literal(delta)):
        return False
    for fact in proven:
        if not _matches_index(target, fact[1]):
            continue
        limit = _limit(fact)
        if limit is not None:
            largest = limit - 1
        elif ((type(fact[0]) is int and fact[0] >= 0 or type(fact[0]) is volatile_view)
              and len(fact) in (3, 4) and type(fact[2]) is int and fact[2] >= -1):
            # index + slack < len and len <= 2**63 - 1.
            largest = (1 << 63) - 2 - fact[2]
        else:
            continue
        if 0 <= largest <= _MAX - delta.value:
            return True
    return False
