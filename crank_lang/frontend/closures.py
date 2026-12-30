"""Closure literals, slice 1 (docs/design/closures-design.md).

A literal passed to a `ref fn` parameter specialises the callee per literal:
the literal's body becomes an ordinary function whose leading parameters are
the captures, the callee is cloned with the `ref fn` parameter replaced by
those captures, and every `f(x)` in the clone becomes a direct call. The
environment is therefore the call's own arguments: no allocation, no
indirect call, and every backend sees only plain functions.
"""
from copy import copy
import re

from crank_lang.frontend.frontend import (Binding, Fault, FUNCTION_VALUE_SCALARS, VOID, Node, Ty, _TYPE_TYPE,
                                          _numeric_literal, _snapshot_template, _string_literal, clone_ast, forget_declaration,
                                          is_function_type, type_operand)
from crank_lang.frontend.instance_chains import asking

_NO_SYNTAX = frozenset({Ty, str, bool, int, type(None)})  # exact types of attributes that hold no node


def is_ref_fn_param(param):
    return bool(param.attrs.get("readonly")) and is_function_type(param.attrs["type"])


def _body_summary(fn):
    """A literal suffices. Otherwise return all possible template callees."""
    called = set()
    for node in _nodes(fn.children):
        if node.kind == "closure":
            return True, called
        if node.kind == "call" and node.children and node.children[0].kind == "name":
            called.add(node.children[0].value)
    return False, called


def collect_templates(checker):
    """Pristine copies of every function with a `ref fn` parameter, and of
    generic functions that pass a closure literal on."""
    checker.closure_templates = {}
    checker.closure_count = 0
    templates, candidates, functions = set(), [], []
    for fn in checker.program.children:
        if fn.kind != "fn" or fn.attrs.get("foreign"): continue
        functions.append(fn)
        # Hosts need at least one comptime parameter, all of type Type.
        # A ref fn parameter makes a template regardless of the others.
        generic, types_only = False, True
        for param in fn.attrs["params"]:
            if is_ref_fn_param(param):
                templates.add(fn.value)
                break
            if param.attrs["comptime"]:
                generic = True
                if param.attrs["type"] != _TYPE_TYPE: types_only = False
        else:
            if generic and types_only: candidates.append(fn)

    # Propagate from known templates to their generic callers. Even a
    # recursive group only enters the worklist once per name. The final
    # copies stay in declaration order, independent of discovery order.
    callers = {fn.value: [] for fn in candidates}
    for fn in candidates:
        literal, called = _body_summary(fn)
        if literal or not called.isdisjoint(templates):
            templates.add(fn.value)
        else:
            for name in called:
                if name in callers: callers[name].append(fn.value)
    pending = [name for name in templates if name in callers]
    while pending:
        for name in callers[pending.pop()]:
            if name not in templates:
                templates.add(name)
                pending.append(name)
    for fn in functions:
        if fn.value in templates:
            checker.closure_templates[fn.value] = _snapshot_template(fn)


def must_check(checker, fn):
    """Bodies that create or call specialisations are never reused: checking
    them is what emits the specialised functions.

    A checker with nothing to reuse checks every body, so it is not searched."""
    templates = getattr(checker, "closure_templates", None)
    if not templates:
        return False
    if getattr(checker, "_source_body_reuse", None) is None and getattr(checker, "_analysis_reuse", None) is None:
        return False
    # The nodes are those of _nodes, whose order does not matter here.
    stack = list(fn.children)
    pop, push, extend = stack.pop, stack.append, stack.extend
    while stack:
        node = pop()
        if type(node) is not Node and not isinstance(node, Node): continue
        kind = node.kind
        if kind == "closure":
            return True
        children = node.children
        if kind == "call":
            head = children[0]
            if head.kind == "name" and head.value in templates:
                return True
        if children: extend(children)
        for key, value in node.attrs.items():
            if type(value) in _NO_SYNTAX: continue
            if key == "fields": extend(value.values())
            elif isinstance(value, Node): push(value)
            elif value and isinstance(value, list): extend(value)
    return False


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
        if node.children: stack.extend(node.children)
        attrs = node.attrs
        if not attrs: continue
        if "fields" in attrs: stack.extend(attrs["fields"].values())
        for value in attrs.values():
            kind = type(value)
            if kind in _NO_SYNTAX: continue
            if kind is Node or isinstance(value, Node): stack.append(value)
            elif value and isinstance(value, list): stack.extend([v for v in value if isinstance(v, Node)])


def bound_names(body):
    """Every name a literal's body binds: locals, loop variables, pattern fields and match payloads."""
    names = set()
    for node in _nodes(body):
        if node.kind in {"bind", "for"} and isinstance(node.value, str): names.add(node.value)
        pattern = node.attrs.get("pattern") if node.kind in {"destructure", "arm"} else None
        if isinstance(pattern, dict): names |= {field.value for field in pattern.values()}
        if node.kind == "arm" and node.attrs.get("payload_name"): names.add(node.attrs["payload_name"])
    return names


def _bind(node, names):
    """Add what one node binds: a local, loop variable, pattern field or match payload."""
    kind = node.kind
    if kind == "bind" or kind == "for":
        if isinstance(node.value, str): names.add(node.value)
    elif kind == "destructure" or kind == "arm":
        pattern = node.attrs.get("pattern")
        if isinstance(pattern, dict): names.update(field.value for field in pattern.values())
        if kind == "arm" and node.attrs.get("payload_name"): names.add(node.attrs["payload_name"])


def body_names(body, into_literals=False):
    """bound_names(body) and the names the body reads, from one walk.

    A nested literal reads only its captures, since its own parameters and
    locals are checked when it is lifted; with into_literals its body is read
    like any other node. What it binds counts in either case. The names come
    in the order _nodes visits them."""
    bound, read, nested = set(), [], []
    stack = list(body)
    while stack:
        node = stack.pop()
        if not isinstance(node, Node):
            continue
        kind = node.kind
        if kind == "name":
            read.append(node)
        elif kind == "closure" and not into_literals:
            read.extend(node.attrs["captures"])
            nested.append(node)
            continue
        else:
            _bind(node, bound)
        stack.extend(node.children)
        attrs = node.attrs
        if attrs:
            if "fields" in attrs: stack.extend(attrs["fields"].values())
            for value in attrs.values():
                if isinstance(value, Node): stack.append(value)
                elif isinstance(value, list): stack.extend([v for v in value if isinstance(v, Node)])
    if nested: bound |= bound_names(nested)
    return bound, read


def _in_scope(checker, name):
    return any(name in scope for scope in checker.scopes)


def _by_address(mode, ty):
    """A ref capture of a scalar passes its value: nothing writes the place while a
    plain call runs, and a task holds it until its join (ref_capture, read by
    task_loans.lend), so the copy cannot go stale."""
    return mode == "ref" and not (ty.elem is None and ty.name in FUNCTION_VALUE_SCALARS)


def _param(token, name, ty, readonly, mutable=False):
    attrs = {"type": ty, "mutable": mutable, "comptime": False}
    if readonly: attrs["readonly"] = True
    return Node("param", token, name, attrs=attrs)


def _function_head(token, function, shadowed):
    """A local or parameter in a rewritten call may shadow the function."""
    return Node("name", token, function, attrs={"names_top_level": True} if shadowed else {})


def _function_name(checker, name):
    """A name for a function that is made here; the program may have one of its own under this name."""
    while name in checker.functions: name += "_"
    return name


def place_root(node):
    """The local that a place such as `mut p.items[0]` belongs to, or None."""
    while node.kind in {"prefix", "member", "index", "slice"}: node = node.children[0]
    return node.value if node.kind == "name" else None


def _rename_hidden(hidden, names):
    """Give the parameter of a capture another name if the copied body has or reads one like it.
    `hidden` has, for each, its place in the names of its target and the parameter."""
    for captures, index, param in hidden:
        while param.value in names: param.value += "_"
        names.add(param.value)
        captures[index] = (param.value, captures[index][1])


def _argument(token, name, mutable):
    """A capture forwarded as an argument; a mut capture is an explicit mut borrow.

    The mark keeps every capture a borrow for the overlap rule, also one that
    _by_address passes as a value: the callee must not write the place."""
    value = Node("name", token, name, attrs={"capture": True})
    return Node("prefix", token, "mut", [value]) if mutable else value


def _lift(checker, literal, want, number, nth=0):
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
        binding = checker.lookup(capture.value, capture)
        ty = binding.ty
        # As in any other argument, a borrowed reference stands for its pointee; a copy takes the reference.
        if ty.name == "ref" and (mode == "ref" or mode == "mut" and binding.writable_result): ty = ty.elem
        if ty.name in checker.dyn_views or checker.exclusive_record(ty):
            checker.fail("E171", "A borrowed trait view cannot be captured", capture)
        if mode == "copy" and checker.owns_value(ty):
            checker.fail("E232", f"Cannot copy-capture owner {capture.value}", capture, "Capture it with ref.")
        captures.append((capture, ty))
    complete(literal, want)
    params = literal.attrs["params"]
    if (len(params) != len(want.args) or any(p.attrs["type"] != a for p, a in zip(params, want.args))
            or literal.attrs["return"] != want.elem):
        checker.fail("E234", f"Closure does not match {want}", literal)
    if checker.index_sink is not None: checker.index_sink.closure(literal)
    for p in params:
        if p.value in seen:
            checker.fail("E235", f"Closure parameter {p.value} shadows a capture", p)
    declared = seen | {p.value for p in params}
    body = literal.children
    bound, read = body_names(body)
    declared |= bound
    for n in read:
        if n.value not in declared and _in_scope(checker, n.value):
            checker.fail("E229", f"Closure uses {n.value} without capturing it", n, capture_hint(literal, n.value))
    # The literals of one call share its number.
    name = _function_name(checker, f"closure{number}{'_' + str(nth) if nth else ''}__{''.join(c if c.isalnum() else '_' for c in str(checker.current.value))}")
    # Its stable name counts the literals of one function, not of the program.
    literals = checker.__dict__.setdefault("closure_literals", {})
    literals[checker.current.value] = literals.get(checker.current.value, 0) + 1
    checker.made_names[name] = f"closure {literals[checker.current.value]} in {checker.current.value}"
    lifted = Node("fn", literal.token, name, body,
                  {"params": [_param(c.token, c.value, ty, _by_address(c.attrs["mode"], ty), c.attrs["mode"] == "mut") for c, ty in captures]
                             + [_param(p.token, p.value, p.attrs["type"], False) for p in params],
                   "return": literal.attrs["return"], "using": None, "constraints": [], "closure": True})
    return lifted, captures


def untyped(literal):
    """Whether a literal leaves out the types of its parameters."""
    return any(p.attrs["type"] is None for p in literal.attrs["params"])


def complete(literal, want):
    """Write what a literal leaves out: the parameter types and result of `want`.

    From here on the short form and the long one are the same tree."""
    params = literal.attrs["params"]
    if len(params) == len(want.args):
        for p, ty in zip(params, want.args):
            if p.attrs["type"] is None: p.attrs["type"] = ty
    if literal.attrs["return"] is None: literal.attrs["return"] = want.elem


def capture_hint(literal, name, mode="copy"):
    """Where a missing capture goes, shown on the head of the literal itself.
    mode is the one the name can be captured with there."""
    captures = ", ".join([f"{c.attrs['mode']} {c.value}" for c in literal.attrs["captures"]] + [f"{mode} {name}"])
    params = ", ".join(p.value for p in literal.attrs["params"])
    return f"Add it to the capture list, e.g. [{mode} {name}]: fn [{captures}]({params}) {{ ... }}."


def _forwarding_literal(token, target, names, want):
    """`g(xs, f)` inside a specialisation: f becomes a literal that calls its
    target with the same captures, so g is specialised in turn."""
    params = [Node("param", token, f"arg{i}", attrs={"type": ty, "mutable": False, "comptime": False})
              for i, ty in enumerate(want.args)]
    call = Node("call", token, children=[_function_head(token, target, any(p.value == target for p in params)),
                                         *(_argument(token, name, mode == "mut") for name, mode in names),
                                         *(Node("name", token, p.value) for p in params)], attrs={"supplied": "closure"})
    body = [Node("expr", token, children=[call]) if want.elem == VOID else Node("return", token, children=[call])]
    captures = [Node("capture", token, name, attrs={"mode": mode}) for name, mode in names]
    return Node("closure", token, None, body, {"captures": captures, "params": params, "return": want.elem,
                                               "forwarded": (target, names, want)})


def _check_in_template(checker, template, n):
    """A call inside a template body: only checked, since the template itself
    is never emitted; its specialisations are checked again with real targets."""
    mapping = _type_arguments(checker, template, n.children[1:])
    if template.attrs.get("dyn_params"):
        # This path returns before the ordinary call checker can recognize
        # a forwarded view or a constructor. Concrete copies check again
        # with the actual callback captures in place of each ref fn.
        from crank_lang.frontend.dyn_views import arguments
        arguments(checker, template, n.children[1:])
    for p, arg in zip(template.attrs["params"], n.children[1:]):
        if p.attrs["comptime"]:
            continue
        want = checker.substitute(p.attrs["type"], mapping) if mapping else p.attrs["type"]
        if is_ref_fn_param(p):
            if arg.kind == "closure":
                _lift(checker, arg, want, 0)
            elif arg.kind == "name" and _in_scope(checker, arg.value):
                got = checker.lookup(arg.value, arg).ty
                if got != want:
                    checker.fail("E234", f"{arg.value} has type {got}, expected {want}", arg)
            elif arg.kind == "name" and arg.value in checker.functions:
                got = checker.function_value(Node("name", arg.token, arg.value))
                # Against abstract type parameters a named function is checked
                # per concrete copy, where the types are known.
                if got != want and not _mentions(want, checker.generics):
                    checker.fail("E234", f"{arg.value} has type {got}, expected {want}", arg)
            else:
                checker.fail("E233", f"Parameter {p.value} takes a closure literal or a named function", arg)
            continue
        actual = arg.children[0] if arg.kind == "prefix" and arg.value == "mut" else arg
        checker.expect_data(want, actual)
        checker.expect_type(want, checker.expr(actual), actual)
    return checker.substitute(template.attrs["return"], mapping) if mapping else template.attrs["return"]


_TYPE_KEYS = ("type", "resolved", "return", "enum_type", "instance_type", "key_policy_type")
_TYPE_KEY_SET = frozenset(_TYPE_KEYS)
_IDENTIFIER = re.compile(r"[A-Za-z_]\w*")


def display(checker, message):
    """Speak of a specialised copy by the user's function name: `each__closure3`
    reads as `each`, a lifted literal as `closure in main`."""
    names = getattr(checker, "display_names", None)
    if not names:
        return message
    return _IDENTIFIER.sub(lambda m: names.get(m.group(0), m.group(0)), message)


def report(checker, diagnostic):
    """Record a body diagnostic under user names; a specialised copy repeats
    its template's mistakes at the same place, which is reported once. What only
    follows from an error is dropped, but never as the one error of a program."""
    if diagnostic.follows and checker.diagnostics: return
    if getattr(checker, "display_names", None):
        diagnostic = type(diagnostic)(diagnostic.code, display(checker, diagnostic.message),
                                      diagnostic.token, display(checker, diagnostic.hint),
                                      notes=tuple((display(checker, text), token) for text, token in diagnostic.notes))
        where = (diagnostic.code, diagnostic.message, diagnostic.token.file, diagnostic.token.line, diagnostic.token.col)
        if any((d.code, d.message, d.token.file, d.token.line, d.token.col) == where for d in checker.diagnostics):
            return
        instance = getattr(checker, "current", None) is not None and checker.current.attrs.get("instance")
        if instance and diagnostic.code != "E183":  # whose message names the copies
            note = f"In the copy of {_display_name(checker, checker.current.value)} for {instance}."
            diagnostic.hint = f"{diagnostic.hint} {note}" if diagnostic.hint else note
    if not checker.diagnostics and getattr(checker, "current", None) is not None:
        checker.first_fault = diagnostic, checker.current.value  # the copy it lies in (Lowerer._name_calls)
    checker.diagnostics.append(diagnostic)


def _display_name(checker, name):
    return getattr(checker, "display_names", {}).get(name, name)


def _probe(checker):
    """Reuse type declarations while keeping speculative checks out of the
    caller's inferred call report, editor index and specialization list."""
    probe = copy(checker)
    probe.index_sink = None
    probe.diagnostics, probe.inferred_calls, probe.return_candidates = [], [], []
    probe.return_conflict = None
    probe.instances, probe.allocating, probe.failed_catches = set(), set(), set()
    probe.generic_calls, probe.generic_numbers = {}, {}
    return probe


def _return_types(checker, literal, params):
    """Check a scratch body with just the captures and known parameters in
    scope. The real lifted function still checks all paths and ownership."""
    probe = _probe(checker)
    probe.scopes = [{}]
    probe.caps, probe.loop, probe.loop_labels, probe.unsafe_depth = [], 0, [], 0
    probe.active_iteration, probe.frozen_iteration = {}, frozenset()
    probe.previous_statement = None
    probe.handler_names, probe._disjoint_iteration_names = set(), set()
    for capture in literal.attrs["captures"]:
        ty = checker.lookup(capture.value, capture).ty
        probe.scopes[0][capture.value] = Binding(ty, capture.attrs["mode"] == "mut")
    for p, ty in zip(literal.attrs["params"], params):
        probe.scopes[0][p.value] = Binding(ty, False)
    probe.ret = VOID
    probe.block(clone_ast(literal).children)
    return probe.return_candidates, probe.return_conflict


def _infer_types(checker, template, n, expected):
    """Bind concrete runtime arguments, expected result and callback
    signatures before probing callback bodies with known inputs."""
    callee, args, params = n.children[0], n.children[1:], template.attrs["params"]
    pairs = checker.inference_pairs(template, params, args)
    if pairs is None:
        checker.argument_count_error(template, args, n)
    unbound, mapping, sources = {p.value for p in params if p.attrs["comptime"]}, {}, {}

    def bind(declared, got, p, arg):
        checker.infer_comptime(declared, got, mapping, unbound, sources, (p.value, got), callee.value, arg, template)

    for p, arg in pairs:
        if is_ref_fn_param(p) or _numeric_literal(arg) or _string_literal(arg) or "open_data" in arg.attrs: continue
        # The call is checked again with its types, so this look leaves no mark on it.
        actual = clone_ast(arg.children[0] if arg.kind == "prefix" and arg.value == "mut" else arg)
        probe = _probe(checker)
        bind(p.attrs["type"], probe.read_through(actual, probe.expr(actual, projection_base=True), owning=True), p, arg)
    checker.infer_result(template, expected, mapping, unbound, sources, n)
    pending = []
    for p, arg in pairs:
        if not unbound or not is_ref_fn_param(p): continue
        signature = p.attrs["type"]
        if arg.kind == "name" and arg.value in checker.functions and not _in_scope(checker, arg.value):
            got = checker.function_value(Node("name", arg.token, arg.value))
            for declared, given in zip(signature.args, got.args): bind(declared, given, p, arg)
            bind(signature.elem, got.elem, p, arg)
        if arg.kind != "closure" or len(arg.attrs["params"]) != len(signature.args): continue
        for declared, given in zip(signature.args, arg.attrs["params"]):
            if given.attrs["type"] is not None: bind(declared, given.attrs["type"], p, arg)
        if arg.attrs["return"] is not None:
            bind(signature.elem, arg.attrs["return"], p, arg)
        else:
            pending.append((p, arg))
    # A callback's result may supply the next callback's parameter type.
    # Each body gets at most one probe and no cyclic constraint is guessed.
    conflicts = []
    while unbound and pending:
        before = len(unbound)
        deferred = []
        for p, arg in pending:
            signature = p.attrs["type"]
            if not checker.mentions_unbound(signature.elem, unbound): continue
            if any(checker.mentions_unbound(t, unbound) for t in signature.args):
                deferred.append((p, arg))
                continue
            inputs = [checker.substitute(t, mapping) for t in signature.args]
            results, conflict = _return_types(checker, arg, inputs)
            if conflict is not None and not results:
                conflicts.append((signature.elem, conflict))
            for result, statement in results:
                bind(signature.elem, result, p, statement)
        if len(unbound) == before: break
        pending = deferred
    for p, arg in pairs:
        if unbound and is_ref_fn_param(p) and arg.kind == "closure" and untyped(arg):
            missing = set().union(*(checker.unbound_in(ty, unbound) for ty in p.attrs["type"].args))
            if missing:
                written = ", ".join(f"{q.value}: i32" for q in arg.attrs["params"])
                checker.fail("E360", f"The closure for {p.value} of {checker.function_display(callee.value)} must write its parameter types: "
                                     f"no other argument gives {min(missing)}", arg,
                             f"{p.value} is {p.attrs['type']}; write the types, e.g. fn ({written}) {{ ... }}, "
                             f"or write {min(missing)} in the call.")
    # A later callback may have supplied the result type. Only replace the
    # final missing-argument E360 if this result still needs that inference.
    if unbound:
        for result, conflict in conflicts:
            if checker.mentions_unbound(result, unbound):
                raise Fault(conflict.code, conflict.message, conflict.token, conflict.hint, notes=conflict.notes)
    checker.rewrite_inferred_call(n, callee.value, params, args, mapping, unbound)


def _type_arguments(checker, template, args):
    """The concrete types a call passes to the callee's comptime Type parameters."""
    params, mapping = template.attrs["params"], {}
    for p, arg in zip(params, args):
        if not p.attrs["comptime"]:
            continue
        if p.attrs["type"] != _TYPE_TYPE:
            checker.fail("E233", "A ref fn template cannot take comptime usize parameters yet", arg)
        ty = checker.resolve_data_type(type_operand(arg), arg)
        checker.valid_type(ty, arg, allow_slice=True)
        mapping[p.value] = ty
        if template.attrs.get("bounds"):
            from crank_lang.frontend.traits import check_bound
            check_bound(checker, template, p, ty, arg)
    return mapping


def _mentions(ty, names):
    if not isinstance(ty, Ty):
        return False
    return ty.name in names or _mentions(ty.elem, names) or any(_mentions(a, names) for a in ty.args)


def _type_node(token, ty):
    """The call-shaped type operand that reads back as `ty` (inverse of type_operand)."""
    if ty.elem is None and ty.size is None and not ty.args:
        return Node("name", token, ty.name)
    if ty.size is None and ty.args and ty.elem is None:
        return Node("call", token, children=[Node("name", token, ty.name), *(_type_node(token, a) for a in ty.args)])
    if ty.name == "buffer" and ty.elem is not None and not ty.args:
        return Node("call", token, children=[Node("name", token, "Buffer"), _type_node(token, ty.elem)])
    return None


def _instantiate(checker, spec, mapping):
    """Replace comptime Type parameters by the call's concrete types, so the
    copy is an ordinary monomorphic function (one copy per literal and type).
    Return the body traversal if its shape is unchanged."""
    nodes = list(_nodes([spec]))
    replaced, seen = {}, set()
    for position, node in enumerate(nodes):
        if node.kind == "name":
            # GenericData leaves the symbolic owner of Enum(T).Variant on its
            # name node. Concrete constructors use the instance name directly.
            if "applied_type" in node.attrs:
                node.value = checker.substitute(node.attrs.pop("applied_type"), mapping).name
            # Parents precede children. Repair a replaced leaf when its old
            # traversal entry arrives. A shared node (even via an attribute
            # visited before the parent) still needs a fresh body traversal.
            if replaced is not None and node.value in mapping:
                key = id(node)
                if key in seen:
                    replaced = None
                else:
                    seen.add(key)
                    if key in replaced: nodes[position] = replaced[key]
        # Most nodes in a pristine template have no type operands. Preserve
        # substitution order on the nodes that do (it can create instances).
        if node.attrs and not _TYPE_KEY_SET.isdisjoint(node.attrs):
            for key in _TYPE_KEYS:
                ty = node.attrs.get(key)
                if isinstance(ty, Ty):
                    node.attrs[key] = checker.substitute(ty, mapping)
        if not node.children: continue
        for index, child in enumerate(node.children):
            if isinstance(child, Node) and child.kind == "name" and child.value in mapping:
                replacement = _type_node(child.token, mapping[child.value])
                if replacement is None:
                    checker.fail("E233", f"Type {mapping[child.value]} cannot be passed on from a ref fn template yet", child)
                node.children[index] = replacement
                if replaced is not None:
                    if replacement.kind != "name" or child.children or child.attrs:
                        replaced = None  # a compound operand can change the walk
                    else:
                        replaced[id(child)] = replacement
    if replaced is None: return None
    # _nodes visits the body last, after all signature attributes.
    if not spec.children: return []
    start = next(i for i, node in enumerate(nodes) if node is spec.children[-1])
    del nodes[:start]
    return nodes


def _fresh_names(targets):
    """Every name a specialisation writes into the clone for these targets:
    the functions called, the hidden capture parameters and the parameters
    of a forwarding literal."""
    names = set()
    for target, captures, want in targets.values():
        names.add(target)
        names.update(name for name, _ in captures)
        names.update(f"arg{i}" for i in range(len(want.args)))
    return names


def specialise_call(checker, n, expected=None):
    """Rewrite `callee(..., fn [caps](..) {..}, ...)` into a direct call of a clone."""
    callee = n.children[0]
    template = checker.closure_templates[callee.value]
    params, args = template.attrs["params"], n.children[1:]
    if len(args) != len(params):
        _infer_types(checker, template, n, expected)
        args = n.children[1:]
    if getattr(checker, "return_candidates", None) is not None:
        # A nested call contributes its signature without emitting a clone.
        mapping = _type_arguments(checker, template, args)
        return checker.substitute(template.attrs["return"], mapping)
    if checker.current.kind == "fn" and checker.current.value in checker.closure_templates:
        return _check_in_template(checker, template, n)
    mapping = _type_arguments(checker, template, args)
    if checker.generics and any(_mentions(ty, checker.generics) for ty in mapping.values()):
        checker.fail("E233", f"A generic function cannot pass its own type parameters to {callee.value} yet", n,
                     "Call it with a concrete element type.")
    from crank_lang.frontend.generic_data import CONTENT_NAMES, _instance_number
    checker.closure_count += 1
    number = checker.closure_count
    targets, extra_params, extra_args, kept, key, lifted_count = {}, [], [], [], [callee.value], 0
    if mapping: key.append(tuple((name, str(ty)) for name, ty in mapping.items()))
    all_forwarded = True
    renamed = []  # what _rename_hidden takes
    placed = {}  # ref fn parameter -> the parameters of its captures, if they stand in its place
    for position, (p, arg) in enumerate(zip(params, args)):
        if p.attrs["comptime"]:
            continue
        if not is_ref_fn_param(p):
            kept.append(arg)
            continue
        want = checker.substitute(p.attrs["type"], mapping) if mapping else p.attrs["type"]
        if arg.kind == "closure" and "forwarded" in arg.attrs:
            # The captures pass straight through to the original target, and the
            # shape (target, modes, types) names the specialisation, so a
            # recursive template reuses its own clone instead of growing.
            target, outer, given = arg.attrs["forwarded"]
            if given != want:
                checker.fail("E234", f"Forwarded closure has type {given}, expected {want}", arg)
            names, shape = [], []
            for index, (name, mode) in enumerate(outer):
                ty = checker.lookup(name, arg).ty
                hidden = f"{p.value}__{index}"
                extra_params.append(_param(arg.token, hidden, ty, mode == "ref", mode == "mut"))
                extra_args.append(_argument(arg.token, name, mode == "mut"))
                renamed.append((names, len(names), extra_params[-1]))
                names.append((hidden, mode))
                shape.append((mode, str(ty)))
            targets[p.value] = (target, names, want)
            if key is not None: key.append((p.value, target, tuple(shape)))
        elif arg.kind == "closure":
            all_forwarded = False
            key = None
            if not lifted_count and CONTENT_NAMES[0]:
                # A literal inside a generic declaration may be lifted in the defining
                # unit and again by several importers. The first literal ordinal in the
                # enclosing function identifies the call independently of check order.
                previous = getattr(checker, "closure_literals", {}).get(checker.current.value, 0)
                number = _instance_number(("literal", checker.current.value, previous))
            lifted, captures = _lift(checker, arg, want, number, lifted_count)
            checker.__dict__.setdefault("display_names", {})[lifted.value] = (
                f"closure in {_display_name(checker, checker.current.value)}")
            checker.program.children.append(lifted)
            checker.functions[lifted.value] = lifted
            checker.chains.record(lifted.value, lifted.value, (), asking(checker), n.token)
            lifted_count += 1
            names, here, given = [], extra_params, extra_args
            # The captures go last, unless a later argument can change one: a literal reads them where it stands.
            later = args[position + 1:] if captures else []
            if any(a.kind not in {"name", "literal"} for a in later):
                changed = {m.value if m.attrs.get("mode") == "mut" else place_root(m) for m in _nodes(later)
                           if m.kind == "prefix" and m.value == "mut" or m.attrs.get("mode") == "mut"}
                if not changed.isdisjoint(capture.value for capture, _ in captures): here, given = placed.setdefault(p.value, []), kept
            for capture, ty in captures:
                hidden = f"{p.value}__{capture.value}"
                mutable = capture.attrs["mode"] == "mut"
                here.append(_param(capture.token, hidden, ty, _by_address(capture.attrs["mode"], ty), mutable))
                # A scalar ref capture passes a copy, yet a task that has it still reads the variable (task_loans.lend).
                if capture.attrs["mode"] == "ref": here[-1].attrs["ref_capture"] = True
                given.append(_argument(capture.token, capture.value, mutable))
                mode = "mut" if mutable else "ref" if _by_address(capture.attrs["mode"], ty) else "copy"
                renamed.append((names, len(names), here[-1]))
                names.append((hidden, mode))
            targets[p.value] = (lifted.value, names, want)
        elif arg.kind == "name" and arg.value in checker.functions and not _in_scope(checker, arg.value):
            got = checker.function_value(Node("name", arg.token, arg.value))
            if got != want:
                checker.fail("E234", f"{arg.value} has type {got}, expected {want}", arg)
            all_forwarded = False
            targets[p.value] = (arg.value, [], want)
            if key is not None: key.append((p.value, arg.value, ()))
        else:
            checker.fail("E233", f"Parameter {p.value} takes a closure literal or a named function", arg)
    if targets and all_forwarded:
        n.attrs["forwards_closures"] = True
    specs = checker.__dict__.setdefault("closure_specs", {})
    key = tuple(key) if key is not None else None
    # Only the selected specialization's name can be shadowed at this call.
    if key is not None and key in specs:
        name = specs[key]
        n.children = [_function_head(callee.token, name, _in_scope(checker, name)), *kept, *extra_args]
        return None
    if key is not None and CONTENT_NAMES[0]:
        # Without a literal, a named or forwarded target has one copy across
        # callers, just as it does in the whole-program specs table.
        number = _instance_number(("template", key))
    spec = clone_ast(template)
    spec.value = _function_name(checker, f"{callee.value}__closure{number}")
    if key is not None: specs[key] = spec.value
    passed = ", ".join(f"{parameter} = {target} {names}" for parameter, (target, names, _) in targets.items())
    checker.made_names[spec.value] = f"{callee.value} of {key or mapping}: {passed}"
    spec.attrs.pop("export", None)
    forget_declaration(spec)
    checker.__dict__.setdefault("display_names", {})[spec.value] = _display_name(checker, callee.value)
    spec.attrs["params"] = [part for q in spec.attrs["params"] if not q.attrs["comptime"]
                            for part in (placed.get(q.value, ()) if q.value in targets else (q,))] + extra_params
    nodes = None
    if mapping:
        spec.attrs["instance"] = ", ".join(f"{name} = {ty}" for name, ty in mapping.items())
        nodes = _instantiate(checker, spec, mapping)
    if nodes is None: nodes = _nodes(spec.children)
    callees, taken = set(), {q.value for q in template.attrs["params"]}
    # Count references while gathering names. Rewriting must wait until all
    # hidden names are settled, but only calls need to be revisited then.
    calls, stray = [], 0
    for node in nodes:
        # A local or loop variable already contributes its spelling here.
        # Only patterns and payloads hide more bound names in attributes.
        if isinstance(node.value, str): taken.add(node.value)
        kind = node.kind
        if kind == "call": calls.append(node)
        elif kind == "name" and node.value in targets: stray += 1
        elif kind == "arm" or kind == "destructure": _bind(node, taken)
    if renamed: _rename_hidden(renamed, set(taken))
    # Uses of a ref fn parameter that this walk neither calls nor passes on.
    # The second walk, which reports one, runs only if some are left or a name
    # this rewrite writes is itself the name of a ref fn parameter.
    for node in calls:
        for index, argument in enumerate(node.children[1:], 1):
            if argument.kind == "name" and argument.value in targets:
                node.children[index] = _forwarding_literal(argument.token, *targets[argument.value])
                stray -= 1
        if node.children[0].kind == "name" and node.children[0].value in targets:
            head = node.children[0]
            target, names, _ = targets[head.value]
            callees.add(id(head))
            node.children = [_function_head(head.token, target, target in taken),
                             *(_argument(head.token, name, mode == "mut") for name, mode in names), *node.children[1:]]
            callees.add(id(node.children[0]))
            node.attrs["supplied"] = "closure"  # whoever wrote the closure answers for it (semantics/host_uses.py)
            stray -= 1
    if stray or not _fresh_names(targets).isdisjoint(targets):
        for node in _nodes(spec.children):
            if node.kind == "name" and node.value in targets and id(node) not in callees:
                checker.fail("E233", f"ref fn parameter {node.value} can only be called", node,
                             "Non-escaping closures cannot be stored or returned; pass them to another ref fn parameter.")
    checker.program.children.append(spec)
    checker.functions[spec.value] = spec
    checker.chains.record_checked(checker, spec.value, callee.value, tuple(mapping.values()), n.token, lifted_count + 1, closures=True)
    n.children = [_function_head(callee.token, spec.value, _in_scope(checker, spec.value)), *kept, *extra_args]
