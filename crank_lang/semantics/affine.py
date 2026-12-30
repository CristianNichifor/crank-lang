"""Bounded affine normalization; deliberately no general integer solver."""
from dataclasses import dataclass, field

MAX_VALUE = (1 << 31) - 1
MAX_ARRAY = 1_048_576
MAX_TERMS = 32
MAX_NODES = 128
_LIMIT = 1 << 63  # a coefficient or constant must stay strictly inside -2**63..2**63
_EMPTY = frozenset()
_NEW, _SET = object.__new__, object.__setattr__
_ABSENT = object()
_SIGNS = frozenset({"+", "-", "*"})
_COMPARISONS = frozenset({"==", "<=", ">=", "<", ">"})


def fail(message, token, code="E180"):
    from crank_lang.frontend.frontend import Fault
    raise Fault(code, message, token)


@dataclass(frozen=True)
class Affine:
    constant: int = 0
    terms: tuple = ()
    symbols: frozenset = field(default_factory=frozenset, compare=False)

    def __post_init__(self):
        symbols, terms = self.symbols, self.terms
        # A constant keeps the symbols it was given; the union would only copy them.
        if terms or type(symbols) is not frozenset:
            _SET(self, "symbols", symbols | frozenset([n for n,_ in terms]))

    def __deepcopy__(self, memo):
        return self

    def __str__(self):
        parts = [f"{c}*{name}" if c != 1 else name for name, c in self.terms]
        if self.constant or not parts: parts.append(str(self.constant))
        return " + ".join(parts)

    def combine(self, other, scale=1, token=None):
        mine, theirs = self.terms, other.terms
        constant = self.constant + scale * other.constant
        if len(mine) <= 1 and len(theirs) <= 1:
            # At most one term a side: the sorted merge below without its dict and sort.
            if mine:
                (held, coefficient), = mine
                if theirs:
                    (name, value), = theirs
                    if held == name:
                        coefficient += scale * value
                        terms = ((held, coefficient),) if coefficient else ()
                    else:
                        value = scale * value
                        if not value: terms = ((held, coefficient),) if coefficient else ()
                        elif not coefficient: terms = ((name, value),)
                        else: terms = ((held, coefficient), (name, value)) if held < name else ((name, value), (held, coefficient))
                else: terms = ((held, coefficient),) if coefficient else ()
            elif theirs:
                (name, value), = theirs
                value = scale * value
                terms = ((name, value),) if value else ()
            else: terms = ()
        else:
            merged = dict(mine)
            for name, value in theirs: merged[name] = merged.get(name, 0) + scale * value
            terms = tuple(sorted([(n,c) for n,c in merged.items() if c]))
        within = len(terms) <= MAX_TERMS and -_LIMIT < constant < _LIMIT
        if within:
            for _,c in terms:
                if not -_LIMIT < c < _LIMIT: within = False; break
        if not within: fail("Compile-time expression exceeds the term or coefficient limit", token)
        left, right = self.symbols, other.symbols
        if type(left) is not frozenset or type(right) is not frozenset: return Affine(constant, terms, left | right)
        # Both sides already name their own terms, so the union names every term kept here.
        return _built(constant, terms, left if not right or left is right else right if not left else left | right)

    def multiply(self, value, token):
        return _ZERO.combine(self, value, token)

    def substitute(self, mapping, token):
        result = _built(self.constant, (), _EMPTY)
        for name, coefficient in self.terms:
            value = mapping.get(name, _ABSENT)
            if value is _ABSENT: value = _built(0, ((name,1),), frozenset((name,)))
            if type(value) is int: value = Affine(value)
            if not isinstance(value, Affine): fail("Expected an integer compile-time argument", token)
            result = result.combine(value, coefficient, token)
        return result


def _built(constant, terms, symbols):
    """An Affine whose frozenset of symbols already names every term."""
    result = _NEW(Affine)
    _SET(result, "constant", constant); _SET(result, "terms", terms); _SET(result, "symbols", symbols)
    return result


_ZERO = Affine()


_MINUS_ONE = Affine(-1)


def as_affine(value):
    return value if isinstance(value, Affine) else Affine(value)


def _exact_quotient(dividend, divisor, token):
    """dividend / divisor when a positive literal divisor divides every part, else E180.

    The caller's proof is about evaluations that do not trap, so the dividend's
    machine value is its exact integer value c0 + sum(ci * xi). With d > 0
    dividing c0 and every ci, that value is d * q for the integer
    q = c0/d + sum((ci/d) * xi), and a truncating division of an exact multiple
    has no remainder to round: the machine quotient is q. A positive d also
    excludes the one quotient that does not fit, MIN / -1. Anything else is
    refused: a remainder would make the quotient depend on the values.
    """
    d = divisor.constant
    # The divisor must be literal arithmetic: no name may appear in it, even canceled.
    exact = not divisor.terms and not divisor.symbols and d > 0 and not dividend.constant % d
    if exact:
        for _, c in dividend.terms:
            if c % d: exact = False; break
    if not exact:
        fail("Expected an affine integer expression using comptime parameters, literals, +, -, or constant multiplication", token)
    # Keep the dividend's symbols: a canceled read is still a read to the caller.
    return _built(dividend.constant // d, tuple([(name, c // d) for name, c in dividend.terms]), dividend.symbols)


def expression(node, names=None, exact_division=False):
    """Normalize node. exact_division also admits a quotient that _exact_quotient
    proves; it is for runtime bounds whose operations still run and trap in source
    order, and is off for sizes and where constraints, which keep their grammar."""
    count = 0
    def visit(n):
        nonlocal count
        count += 1
        if count > MAX_NODES: fail("Compile-time expression exceeds 128 nodes", n.token)
        kind, value = n.kind, n.value
        if kind == "literal":
            if type(value) is int:
                if not -_LIMIT < value < _LIMIT: fail("Compile-time expression exceeds the term or coefficient limit", n.token)
                return _built(value, (), _EMPTY)
        elif kind == "name":
            if names is None or value in names: return _built(0, ((value,1),), frozenset((value,)))
        elif kind == "member":
            if names is None and n.children[0].kind == "name":
                # namespace.NAME, a constant that module resolution replaces or rejects.
                name = f"{n.children[0].value}.{value}"
                return _built(0, ((name,1),), frozenset((name,)))
        elif kind == "prefix":
            if value == "-": return _ZERO.combine(visit(n.children[0]), -1, n.token)
        elif kind == "binary" and value in _SIGNS:
            first, second = n.children
            left = visit(first); right = visit(second)
            if value != "*": return left.combine(right, 1 if value == "+" else -1, n.token)
            if left.terms and right.terms: fail("Nonlinear compile-time multiplication is not supported", n.token)
            return _ZERO.combine(right, left.constant, n.token) if not left.terms else _ZERO.combine(left, right.constant, n.token)
        elif exact_division and kind == "binary" and value == "/":
            first, second = n.children
            left = visit(first)
            return _exact_quotient(left, visit(second), n.token)
        fail("Expected an affine integer expression using comptime parameters, literals, +, -, or constant multiplication", n.token)
    return visit(node)


def constraints(nodes, names):
    result = []
    if len(nodes) > 32: fail("At most 32 compile-time constraints are allowed", nodes[32].token)
    for node in nodes:
        operator = node.value
        if node.kind != "binary" or operator not in _COMPARISONS:
            fail("A where constraint must compare affine integers", node.token)
        first, second = node.children
        a = expression(first,names); b = expression(second,names)
        difference = a.combine(b,-1,node.token)
        if operator == "<=" or operator == "<": difference = _ZERO.combine(difference,-1,node.token)
        if operator == "<" or operator == ">": difference = difference.combine(_MINUS_ONE,token=node.token)
        result.append(difference)
        if operator == "==": result.append(_ZERO.combine(difference,-1,node.token))
    return result


def proves(value, assumptions, names):
    """Prove value >= 0 using a matching assumption or per-symbol intervals."""
    constant, terms = value.constant, value.terms
    # Only this value's own symbols need an interval; an unknown one defeats the proof
    # unless an assumption states the value outright.
    bounds, known = {}, True
    for name,_ in terms:
        if name in names: bounds[name] = [0,MAX_VALUE]
        else: known = False
    for condition in assumptions:
        held = condition.terms
        if condition is value or condition.constant == constant and held == terms: return True
        if len(held) != 1 or not known: continue
        name,c = held[0]
        bound = bounds.get(name)
        if bound is None: continue
        if c > 0:
            low = -(condition.constant // c)
            if low > bound[0]: bound[0] = low
        else:
            high = condition.constant // -c
            if high < bound[1]: bound[1] = high
    if not known: return False
    total = constant
    for name,c in terms:
        lo,hi = bounds[name]
        total += c * (lo if c > 0 else hi)
    return total >= 0


def concrete(value, token, maximum=MAX_VALUE):
    value = as_affine(value)
    if value.terms: fail("Compile-time expression was not fully specialized", token)
    if not 0 <= value.constant <= maximum:
        fail(f"Compile-time value must be in 0..{maximum}, found {value.constant}", token, "E181")
    return value.constant


def describe(node):
    if node.kind in {"name", "literal"}: return str(node.value)
    if node.kind == "prefix": return f"{node.value}{describe(node.children[0])}"
    return f"({describe(node.children[0])} {node.value} {describe(node.children[1])})"
