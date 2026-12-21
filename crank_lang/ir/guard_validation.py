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
SIGNED_ENDPOINTS = frozenset({"signed-lower", "signed-upper"})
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
    return _valid_comparison(root, holds, item, truth, left, relation, right, _USIZE, 0, _MAX)


def _valid_comparison(root, holds, item, truth, left, relation, right, ty, low, high):
    if (type(holds) is not bool or type(truth) is not bool
            or not _typed(item, BOOL) or item.kind != "binary" or len(item.children) != 2
            or type(item.value) is not str or item.value not in _RELATIONS
            or type(relation) is not str or relation not in ("<", "<=", "==", "!=")
            or not _typed(left, ty) or not _typed(right, ty)):
        return False
    for operand in (left, right):
        if operand.kind == "literal" and (operand.children or type(operand.value) is not int
                                          or not low <= operand.value <= high):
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


def _signed_type(item):
    ty = item.attrs.get("resolved") if _node(item) else None
    if type(ty) is not Ty or type(ty.name) is not str or ty != Ty(ty.name):
        return None
    integer = INTEGER_TYPES.get(ty.name)
    return integer if integer is not None and integer.signed else None


def signed_endpoint(root, holds, item, truth, left, relation, right):
    """Derive an inclusive bound from a forced comparison against a signed literal."""
    integer = _signed_type(left)
    if integer is None or relation not in ("<", "<="):
        return None
    if not _valid_comparison(root, holds, item, truth, left, relation, right,
                             Ty(integer.name), integer.low, integer.high):
        return None
    if left.kind == "literal":
        name, tag, value = right, "signed-lower", left.value + (relation == "<")
    elif right.kind == "literal":
        name, tag, value = left, "signed-upper", right.value - (relation == "<")
    else:
        return None
    key = name.attrs.get("binding")
    if _binding(name, key) and integer.low <= value <= integer.high:
        return (tag, value), key, 0
    return None


def _signed_cast_in_array(index, size, proven, address_taken):
    """Both live endpoints must bound the original signed name before conversion."""
    if not _typed(index, _USIZE) or index.kind != "cast" or len(index.children) != 1:
        return False
    name = index.children[0]
    integer = _signed_type(name)
    if integer is None:
        return False
    key = name.attrs.get("binding")
    if not _binding(name, key) or key in address_taken:
        return False
    lower = upper = None
    for fact in proven:
        if len(fact) != 3 or type(fact[1]) is not int or fact[1] != key or type(fact[2]) is not int or fact[2] != 0:
            continue
        endpoint = fact[0]
        if (type(endpoint) is not tuple or len(endpoint) != 2 or type(endpoint[1]) is not int
                or not integer.low <= endpoint[1] <= integer.high):
            continue
        tag, value = endpoint
        if tag == "signed-lower":
            lower = value if lower is None else max(lower, value)
        elif tag == "signed-upper":
            upper = value if upper is None else min(upper, value)
    return lower is not None and upper is not None and 0 <= lower <= upper < size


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
    if _node(index) and index.kind == "cast":
        return _signed_cast_in_array(index, size, proven, address_taken)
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


def _covered(proven, shorter, view):
    """Walk length inequalities from the witness up to the accessed view."""
    if shorter == view:
        return True
    longer = {}
    for relation, subject, slack, *rest in proven:
        if (type(relation) is tuple and len(relation) == 2 and relation[0] == "covers"
                and not rest and slack == 0):
            longer.setdefault(subject, []).append(relation[1])
    pending = [shorter]
    seen = {shorter}
    while pending:
        for other in longer.get(pending.pop(), ()):
            if other == view:
                return True
            if other not in seen:
                pending.append(other)
                seen.add(other)
    return False


def valid_minimum(proven, view, shorter, length):
    """A minimum needs a literal lower bound and a path to the actual view."""
    return (type(length) is int and 0 < length <= _MAX
            and (("atleast", length), shorter, 0) in proven
            and _covered(proven, shorter, view))


def _has_element(proven, view, largest):
    return any(type(tag) is tuple and tag[0] == "atleast" and subject == view
               and largest < tag[1] for tag, subject, *_ in proven)


def _below(proven, view, item, delta):
    """Find a live inequality implying item + delta < view.len.

    As with steps, the fourth entry in a sum fact is nonnegative. This checks
    only the mathematical upper bound. An actual subtraction also needs a floor.
    """
    largest = None
    for fact in proven:
        if not _matches_index(item, fact[1]):
            continue
        if fact[0] == view and type(fact[2]) is int and fact[2] >= delta:
            return True
        limit = _limit(fact)
        if limit is not None and delta >= 0:
            upper = limit - 1 + delta
            largest = upper if largest is None else min(largest, upper)
    return largest is not None and _has_element(proven, view, largest)


def valid_element(proven, view, shorter, index, proposal):
    """Validate both the bound and the exact operand that Direct Wasm emits."""
    if type(proposal) is not tuple or len(proposal) != 2 or type(proposal[1]) is not int:
        return False
    item, delta = proposal
    if not _covered(proven, shorter, view):
        return False
    if _literal(index):
        return item is index and delta == 0 and _has_element(proven, shorter, index.value)
    if not _typed(index, _USIZE):
        return False
    if index.kind == "binary":
        if index.value not in ("+", "-") or len(index.children) != 2:
            return False
        left, right = index.children
        if item is not left or not _typed(right, _USIZE) or not _literal(right):
            return False
        if delta != (right.value if index.value == "+" else -right.value):
            return False
    elif item is not index or delta != 0:
        return False
    if not _typed(item, _USIZE) or item.kind not in ("name", "member"):
        return False
    if delta < 0 and not any(type(tag) is tuple and tag[0] == "lower" and tag[1] >= -delta
                             and _matches_index(item, key) for tag, key, *_ in proven):
        return False
    return _below(proven, shorter, item, delta)


def valid_range(proven, view, start, end):
    """Check both inequalities for a half-open range, allowing an empty tail."""
    if not _typed(end, _USIZE) or not _below(proven, view, end, -1):
        return False
    if _literal(start):
        return start.value == 0
    if not _typed(start, _USIZE):
        return False
    for relation, key, slack, *others in proven:
        if not _matches_index(start, key):
            continue
        if _matches_index(end, key):
            return True
        if (type(relation) is tuple and len(relation) == 2 and relation[0] == "atmost"
                and type(slack) is int and slack == 0 and not others and _matches_index(end, relation[1])):
            return True
    return False


def reaches_loop_test(loop, *, require_fallthrough):
    """Check that no jump skips the test used by a loop exit proof.

    A false test alone needs only the absence of an escaping break. Facts
    taken from the end of the body also require every back edge to reach
    that point, with no deferred work afterwards.
    """
    if not _node(loop) or loop.kind != "while" or len(loop.children) != 1:
        return False
    label = loop.attrs.get("label")
    pending = [(item, 0) for item in loop.attrs.get("body", ())]
    while pending:
        item, depth = pending.pop()
        if require_fallthrough and item.kind == "defer":
            return False
        if item.kind == "break" or (require_fallthrough and item.kind == "continue"):
            if (item.value is None and depth == 0) or (label is not None and item.value == label):
                return False
        depth += item.kind in ("while", "for")
        for arm in ("body", "else"):
            pending.extend((child, depth) for child in item.attrs.get(arm, ()))
    return True


def _condition_lends(condition):
    """Collect roots lent by the condition, including calls in record fields."""
    lent = set()
    pending = [(condition, False)]
    while pending:
        node, borrowed = pending.pop()
        if borrowed and node.kind == "name":
            lent.add(node.attrs.get("binding"))
        borrowed = borrowed or (node.kind == "prefix" and node.value not in ("!", "-", "not"))
        pending.extend((child, borrowed) for child in node.children)
        pending.extend((child, borrowed) for child in node.attrs.get("fields", {}).values())
    return lent


def validated_invariants(loop, entry, body_end, candidates):
    """Require the proposed inequality independently on both incoming edges."""
    if not candidates or not reaches_loop_test(loop, require_fallthrough=True):
        return frozenset()
    lent = _condition_lends(loop.children[0])

    # The producer proposes at most one inequality per view and index.
    # Check each edge against those requests in a single pass.
    claims = {}
    for proposal in candidates:
        if type(proposal) is not tuple or len(proposal) != 3:
            continue
        view, key, slack = proposal
        if type(view) is not int or type(slack) is not int or slack < -1:
            continue
        if type(key) is tuple and len(key) == 2 and type(key[1]) is str:
            root = key[0]
        else:
            root = key
        if type(root) is int and root not in lent:
            claims[view, key] = proposal
    for edge in (entry, body_end):
        supported = {}
        for fact in edge:
            if len(fact) == 3:
                claim = claims.get(fact[:2])
                if claim is not None and fact[2] >= claim[2]:
                    supported[fact[:2]] = claim
        claims = supported
    return frozenset(claims.values())


def direct_length_bound(condition, holds):
    """Reconstruct a named index's bound from a single comparison with v.len.

    Return None for a different expression form. The third tuple member is
    None when this polarity supplies no upper bound for the index.
    """
    if not (_typed(condition, BOOL) and condition.kind == "binary"
            and len(condition.children) == 2 and condition.value in _RELATIONS):
        return None
    left, right = condition.children
    for index, length in ((left, right), (right, left)):
        if not (_typed(index, _USIZE) and _binding(index, index.attrs.get("binding"))
                and _typed(length, _USIZE) and length.kind == "member"
                and length.value == "len" and len(length.children) == 1):
            continue
        base = length.children[0]
        if not _node(base) or not _binding(base, base.attrs.get("binding")):
            continue
        relation = _RELATIONS[condition.value]
        accepted = [value for value in (0, 1, 2)
                    if (relation(value, 1) if index is left else relation(1, value)) is holds]
        slack = None if 2 in accepted else -1 if 1 in accepted else 0
        return base.attrs["binding"], index.attrs["binding"], slack
    return None
