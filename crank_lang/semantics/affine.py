"""Bounded affine normalization; deliberately no general integer solver."""
from dataclasses import dataclass, field

MAX_VALUE = (1 << 31) - 1
MAX_ARRAY = 1_048_576
MAX_TERMS = 32
MAX_NODES = 128
MAX_SPECIALIZATIONS = 256


def fail(message, token, code="E180"):
    from crank_lang.frontend.frontend import Fault
    raise Fault(code, message, token)


@dataclass(frozen=True)
class Affine:
    constant: int = 0
    terms: tuple = ()
    symbols: frozenset = field(default_factory=frozenset, compare=False)

    def __post_init__(self):
        object.__setattr__(self, "symbols", self.symbols | frozenset(n for n,_ in self.terms))

    def __deepcopy__(self, memo):
        return self

    def __str__(self):
        parts = [f"{c}*{name}" if c != 1 else name for name, c in self.terms]
        if self.constant or not parts: parts.append(str(self.constant))
        return " + ".join(parts)

    def combine(self, other, scale=1, token=None):
        terms = dict(self.terms)
        for name, value in other.terms: terms[name] = terms.get(name, 0) + scale * value
        result = Affine(self.constant + scale * other.constant, tuple(sorted((n,c) for n,c in terms.items() if c)), self.symbols | other.symbols)
        if len(result.terms) > MAX_TERMS or any(abs(x).bit_length() > 63 for x in [result.constant, *(c for _,c in result.terms)]):
            fail("Compile-time expression exceeds the term or coefficient limit", token)
        return result

    def multiply(self, value, token):
        return Affine().combine(self, value, token)

    def substitute(self, mapping, token):
        result = Affine(self.constant)
        for name, coefficient in self.terms:
            value = mapping.get(name, Affine(0, ((name,1),)))
            if type(value) is int: value = Affine(value)
            if not isinstance(value, Affine): fail("Expected an integer compile-time argument", token)
            result = result.combine(value, coefficient, token)
        return result


def as_affine(value):
    return value if isinstance(value, Affine) else Affine(value)


def expression(node, names=None):
    count = 0
    def visit(n):
        nonlocal count
        count += 1
        if count > MAX_NODES: fail("Compile-time expression exceeds 128 nodes", n.token)
        if n.kind == "literal" and type(n.value) is int:
            return Affine().combine(Affine(n.value), token=n.token)
        if n.kind == "name" and (names is None or n.value in names):
            return Affine(0, ((n.value,1),))
        if n.kind == "member" and names is None and n.children[0].kind == "name":
            # namespace.NAME, a constant that module resolution replaces or rejects.
            return Affine(0, ((f"{n.children[0].value}.{n.value}",1),))
        if n.kind == "prefix" and n.value == "-": return visit(n.children[0]).multiply(-1,n.token)
        if n.kind == "binary" and n.value in {"+", "-", "*"}:
            left, right = (visit(c) for c in n.children)
            if n.value != "*": return left.combine(right, 1 if n.value == "+" else -1, n.token)
            if left.terms and right.terms: fail("Nonlinear compile-time multiplication is not supported", n.token)
            return right.multiply(left.constant,n.token) if not left.terms else left.multiply(right.constant,n.token)
        fail("Expected an affine integer expression using comptime parameters, literals, +, -, or constant multiplication", n.token)
    return visit(node)


def constraints(nodes, names):
    result = []
    if len(nodes) > 32: fail("At most 32 compile-time constraints are allowed", nodes[32].token)
    for node in nodes:
        if node.kind != "binary" or node.value not in {"==", "<=", ">=", "<", ">"}:
            fail("A where constraint must compare affine integers", node.token)
        a,b = (expression(c,names) for c in node.children)
        difference = a.combine(b,-1,node.token)
        if node.value in {"<=","<"}: difference = difference.multiply(-1,node.token)
        if node.value in {"<",">"}: difference = difference.combine(Affine(-1),token=node.token)
        result.append(difference)
        if node.value == "==": result.append(difference.multiply(-1,node.token))
    return result


def proves(value, assumptions, names):
    """Prove value >= 0 using a matching assumption or per-symbol intervals."""
    if value in assumptions: return True
    bounds = {name:[0,MAX_VALUE] for name in names}
    for condition in assumptions:
        if len(condition.terms) != 1: continue
        name,c = condition.terms[0]
        if name not in bounds: continue
        if c > 0: bounds[name][0] = max(bounds[name][0], -(condition.constant // c))
        else: bounds[name][1] = min(bounds[name][1], condition.constant // -c)
    total = value.constant
    for name,c in value.terms:
        if name not in bounds: return False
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
