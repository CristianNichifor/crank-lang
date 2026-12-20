"""Read canonical comparisons from a typed guard without rewriting evaluated IR.

Only a true conjunction or a false disjunction establishes both operands.
Negation changes the required outcome. Reversal and offset collection operate
on the values *after* successful evaluation, never on executable expressions.
The bounds pass independently checks candidates against the original nodes.
"""

_REVERSE = {">": "<", ">=": "<="}
_COMPLEMENT = {"<": ">=", "<=": ">", ">": "<=", ">=": "<", "==": "!=", "!=": "=="}


def comparisons(root, holds):
    """Yield the source comparison, its required truth and ordered operands."""
    pending = [(root, holds)]
    for _ in range(64):
        if not pending:
            break
        item, truth = pending.pop()
        if item.kind == "prefix" and item.value == "!":
            pending.append((item.children[0], not truth))
        if item.kind != "binary":
            continue
        if item.value == ("and" if truth else "or"):
            pending.extend((child, truth) for child in item.children)
        elif item.value in _COMPLEMENT:
            left, right = item.children
            relation = item.value if truth else _COMPLEMENT[item.value]
            if relation in _REVERSE:
                left, right = right, left
                relation = _REVERSE[relation]
            yield item, truth, left, relation, right


def offset_index(item, index_key):
    """Collect up to eight literal addends around a single usize binding."""
    amount = 0
    for _ in range(8):
        if item.kind != "binary" or item.value != "+":
            break
        left, right = item.children
        if left.kind == "literal":
            left, right = right, left
        if right.kind != "literal" or type(right.value) is not int or right.value < 0:
            return None
        amount += right.value
        item = left
    key = index_key(item)
    return (key, amount) if key is not None else None
