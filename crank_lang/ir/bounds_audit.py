"""Opt-in validation of backend range-fact transitions against typed IR."""

from crank_lang.ir import guard_validation, pass_verify


def _storage(node):
    if node.kind == "name":
        return node.attrs.get("binding")
    if node.kind == "member" and node.children and node.children[0].kind == "name":
        binding = node.children[0].attrs.get("binding")
        if binding is not None:
            return binding, node.value
    return None


def _writes(nodes):
    # This scan uses written places, not the optimizer's classification of
    # every name occurrence. A write to an element leaves its slice length.
    body = tuple(pass_verify.nodes(nodes))
    call_arguments = {id(argument) for node in body if node.kind == "call"
                      for argument in node.children[1:]}
    for node in body:
        if node.kind == "assign" and node.children:
            place, operation = node.children[0], node.value
        elif node.kind == "prefix" and node.value in {"mut", "move"} and node.children:
            place, operation = node.children[0], node.value
            if operation == "mut" and id(node) in call_arguments:
                operation = "mutable argument"
        else:
            continue
        key = _storage(place)
        if key is not None:
            yield key, operation, place


def _dependencies(fact):
    from crank_lang.ir.bounds_facts import VolatileView

    relation, subject, _, *addends = fact
    if isinstance(relation, tuple):
        tag, value = relation
        if tag == "covers":
            return [(subject, "length"), (value, "length")]
        if tag == "atleast":
            return [(subject, "length")]
        if tag == "atmost":
            return [(subject, "upper"), (value, "lower")]
        if tag == "lower":
            return [(subject, "lower")]
        return [(subject, "upper")]
    view = relation.key if isinstance(relation, VolatileView) else relation
    return [(view, "length"), (subject, "upper"), *((key, "upper") for key in addends)]


def _overwrites(dependency, write):
    key, use = dependency
    changed, operation, place = write
    if key != changed and not (isinstance(key, tuple) and key[0] == changed):
        return False
    ty = place.attrs.get("resolved")
    # A mutable slice parameter receives its own descriptor. A lend may
    # change elements through it, and those writes do not resize the view.
    if use == "length" and operation == "mutable argument" and ty is not None and ty.name == "slice":
        return False
    # Checked usize steps either move in the permitted direction or trap.
    if ty is not None and ty.name == "usize":
        if (use == "upper" and operation == "-=") or (use == "lower" and operation == "+="):
            return False
    return True


def retained(function, statements, facts, *, target=None):
    """Reject live facts crossing a write that can falsify their inequality."""
    if not facts:
        return
    writes = tuple(_writes(statements))
    if not writes:
        return
    for fact in sorted(facts, key=repr):
        for dependency in _dependencies(fact):
            for write in writes:
                if _overwrites(dependency, write):
                    pass_verify.failure("bounds fact retention", function, write[2],
                                        "retained bounds fact crosses a write to its operand", target=target)


def learned(function, node, input_facts, output_facts, *, target=None):
    """Check that post-statement facts have an enforcing path to fall-through."""
    fresh = output_facts - input_facts
    if not fresh:
        return
    condition = node.children[0] if node.children else None
    continuing = None
    holds = False
    if node.kind == "while" and guard_validation.reaches_loop_test(node, require_fallthrough=False):
        continuing = ()
    elif node.kind == "if" and not node.attrs.get("match_scope"):
        then, otherwise = node.attrs.get("body") or (), node.attrs.get("else") or ()
        if then and then[-1].kind in {"return", "break", "continue"}:
            continuing = otherwise
        elif otherwise and otherwise[-1].kind in {"return", "break", "continue"}:
            continuing = then
            holds = True
    elif (node.kind == "expr" and condition is not None and condition.kind == "call"
          and len(condition.children) == 2 and condition.children[0].value == "assert"):
        continuing = ()
        condition = condition.children[1]
        holds = True
    if continuing is None:
        pass_verify.failure("bounds guard dominance", function, node,
                            "learned bounds fact has no enforcing edge to fall-through", target=target)
    retained(function, (condition, *continuing), fresh, target=target)
    direct = guard_validation.direct_length_bound(condition, holds)
    if direct is not None:
        _check_direct_guard(function, condition, fresh, direct, target=target)


def _check_direct_guard(function, condition, fresh, direct, *, target):
    from crank_lang.ir.bounds_facts import VolatileView

    view, index, allowed = direct
    for relation, subject, slack, *addends in fresh:
        if isinstance(relation, tuple):
            continue  # Other fact families have separate rules.
        binding = relation.key if isinstance(relation, VolatileView) else relation
        if allowed is None or binding != view or subject != index or addends or slack > allowed:
            pass_verify.failure("bounds guard validation", function, condition,
                                "learned bounds fact disagrees with its enforcing comparison", target=target)


def element(function, index, view, facts, proposal, *, target=None):
    """Validate the final slice-index proposal against the live fact set."""
    witnesses = {view}
    for relation, subject, _, *_ in facts:
        if isinstance(relation, tuple) and relation[0] == "covers":
            witnesses.add(subject)
    if not any(guard_validation.valid_element(facts, view, witness, index, proposal) for witness in witnesses):
        pass_verify.failure("bounds element validation", function, index,
                            "unchecked index has no matching live range evidence", target=target)
