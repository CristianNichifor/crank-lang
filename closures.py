"""Closure literals, slice 1 (docs/CLOSURES-DESIGN.md).

A literal passed to a `ref fn` parameter specialises the callee per literal:
the literal's body becomes an ordinary function whose leading parameters are
the captures, the callee is cloned with the `ref fn` parameter replaced by
those captures, and every `f(x)` in the clone becomes a direct call. The
environment is therefore the call's own arguments: no allocation, no
indirect call, and every backend sees only plain functions.
"""
from frontend import FUNCTION_VALUE_SCALARS, Node, clone_ast, is_function_type

CAPTURE_MODES = frozenset({"ref", "copy", "mut", "move"})


def is_ref_fn_param(param):
    return bool(param.attrs.get("readonly")) and is_function_type(param.attrs["type"])


def collect_templates(checker):
    """Pristine copies of every function with a `ref fn` parameter."""
    checker.closure_templates = {}
    checker.closure_count = 0
    for n in checker.program.children:
        if n.kind == "fn" and not n.attrs.get("foreign") and any(is_ref_fn_param(p) for p in n.attrs["params"]):
            checker.closure_templates[n.value] = clone_ast(n)


def drop_templates(checker):
    """Templates are checked once and then only their specialisations remain."""
    templates = getattr(checker, "closure_templates", None)
    if not templates:
        return
    checker.program.children = [n for n in checker.program.children
                                if not (n.kind == "fn" and n.value in templates)]
    for name in templates:
        checker.functions.pop(name, None)


def _nodes(roots):
    stack = list(roots)
    while stack:
        node = stack.pop()
        if not isinstance(node, Node):
            continue
        yield node
        stack.extend(node.children)
        for value in node.attrs.values():
            if isinstance(value, Node): stack.append(value)
            elif isinstance(value, list): stack.extend(v for v in value if isinstance(v, Node))


def _in_scope(checker, name):
    return any(name in scope for scope in checker.scopes)


def _by_address(mode, ty):
    """A ref capture of a scalar passes its value: the borrow already forbids
    any write to the place while the call runs, so the copy cannot go stale."""
    return mode == "ref" and not (ty.elem is None and ty.name in FUNCTION_VALUE_SCALARS)


def _param(token, name, ty, readonly, mutable=False):
    attrs = {"type": ty, "mutable": mutable, "comptime": False}
    if readonly: attrs["readonly"] = True
    return Node("param", token, name, attrs=attrs)


def _argument(token, name, mutable):
    """A capture forwarded as an argument; a mut capture is an explicit mut borrow."""
    value = Node("name", token, name)
    return Node("prefix", token, "mut", [value]) if mutable else value


def _lift(checker, literal, want, number):
    """Check one literal against `want` and lift its body to a function."""
    seen, captures = set(), []
    for capture in literal.attrs["captures"]:
        mode = capture.attrs["mode"]
        if capture.value in seen:
            checker.fail("E235", f"Duplicate capture {capture.value}", capture)
        seen.add(capture.value)
        if not _in_scope(checker, capture.value):
            checker.fail("E235", f"Capture {capture.value} is not a local of the enclosing function", capture,
                         "Only enclosing locals and parameters can be captured.")
        if mode == "move":
            checker.fail("E232", "Capture mode move is not available yet", capture,
                         "Non-escaping closures capture with ref, copy or mut.")
        ty = checker.lookup(capture.value, capture).ty
        if mode == "copy" and checker.owns_value(ty):
            checker.fail("E232", f"Cannot copy-capture owner {capture.value}", capture, "Capture it with ref.")
        captures.append((capture, ty))
    params = literal.attrs["params"]
    if (len(params) != len(want.args) or any(p.attrs["type"] != a for p, a in zip(params, want.args))
            or literal.attrs["return"] != want.elem):
        checker.fail("E234", f"Closure does not match {want}", literal)
    for p in params:
        if p.value in seen:
            checker.fail("E235", f"Closure parameter {p.value} shadows a capture", p)
    declared = seen | {p.value for p in params}
    body = literal.children
    declared |= {n.value for n in _nodes(body) if n.kind in {"bind", "for"} and isinstance(n.value, str)}
    for n in _nodes(body):
        if n.kind == "name" and n.value not in declared and _in_scope(checker, n.value):
            checker.fail("E229", f"Closure uses {n.value} without capturing it", n,
                         f"Add it to the capture list, e.g. [copy {n.value}].")
    name = f"closure{number}__{''.join(c if c.isalnum() else '_' for c in str(checker.current.value))}"
    lifted = Node("fn", literal.token, name, body,
                  {"params": [_param(c.token, c.value, ty, _by_address(c.attrs["mode"], ty), c.attrs["mode"] == "mut") for c, ty in captures]
                             + [_param(p.token, p.value, p.attrs["type"], False) for p in params],
                   "return": literal.attrs["return"], "using": None, "constraints": [], "closure": True})
    return lifted, captures


def specialise_call(checker, n):
    """Rewrite `callee(..., fn [caps](..) {..}, ...)` into a direct call of a clone."""
    callee = n.children[0]
    template = checker.closure_templates[callee.value]
    params, args = template.attrs["params"], n.children[1:]
    if len(args) != len(params):
        checker.fail("E108", f"{callee.value} expects {len(params)} arguments, found {len(args)}", n)
    checker.closure_count += 1
    number = checker.closure_count
    targets, extra_params, extra_args, kept = {}, [], [], []
    for p, arg in zip(params, args):
        if not is_ref_fn_param(p):
            kept.append(arg)
            continue
        want = p.attrs["type"]
        if arg.kind == "closure":
            lifted, captures = _lift(checker, arg, want, number)
            checker.program.children.append(lifted)
            checker.functions[lifted.value] = lifted
            names = []
            for capture, ty in captures:
                hidden = f"{p.value}__{capture.value}"
                mutable = capture.attrs["mode"] == "mut"
                extra_params.append(_param(capture.token, hidden, ty, _by_address(capture.attrs["mode"], ty), mutable))
                extra_args.append(_argument(capture.token, capture.value, mutable))
                names.append((hidden, mutable))
            targets[p.value] = (lifted.value, names)
        elif arg.kind == "name" and arg.value in checker.functions and not _in_scope(checker, arg.value):
            got = checker.function_value(Node("name", arg.token, arg.value))
            if got != want:
                checker.fail("E234", f"{arg.value} has type {got}, expected {want}", arg)
            targets[p.value] = (arg.value, [])
        else:
            checker.fail("E233", f"Parameter {p.value} takes a closure literal or a named function", arg)
    spec = clone_ast(template)
    spec.value = f"{callee.value}__closure{number}"
    spec.attrs.pop("export", None)
    spec.attrs["params"] = [q for q in spec.attrs["params"] if q.value not in targets] + extra_params
    callees = set()
    for node in _nodes(spec.children):
        if node.kind == "call" and node.children[0].kind == "name" and node.children[0].value in targets:
            head = node.children[0]
            target, names = targets[head.value]
            callees.add(id(head))
            node.children = [Node("name", head.token, target),
                             *(_argument(head.token, name, mutable) for name, mutable in names), *node.children[1:]]
            callees.add(id(node.children[0]))
    for node in _nodes(spec.children):
        if node.kind == "name" and node.value in targets and id(node) not in callees:
            checker.fail("E233", f"ref fn parameter {node.value} can only be called", node,
                         "Slice 1 closures cannot be stored or forwarded.")
    checker.program.children.append(spec)
    checker.functions[spec.value] = spec
    n.children = [Node("name", callee.token, spec.value), *kept, *extra_args]
