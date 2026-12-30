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
        if tag in {"lower", "signed-lower"}:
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


def assigned(function, node, prior, views, claims, *, target=None):
    """Replay assignment bounds using the typed RHS and surviving input facts."""
    def invalid():
        pass_verify.failure("bounds assignment validation", function, node,
                            "assigned bounds disagree with the source value or live facts", target=target)

    if node.kind == "bind" and node.children and not node.attrs.get("borrow_alias"):
        place, value = node, node.children[0]
    elif node.kind == "assign" and node.value == "=" and node.children[0].kind == "name":
        place, value = node.children
    else:
        invalid()
    dest = place.attrs.get("binding")
    if dest is None or getattr(place.attrs.get("resolved"), "name", None) != "usize":
        invalid()

    def operand(item):
        if getattr(item.attrs.get("resolved"), "name", None) == "usize":
            return _storage(item)
        return None

    allowed = set()
    if value.kind == "literal" and type(value.value) is int and value.value > 0:
        allowed.add((("lower", value.value), dest, 0))
    elif value.kind == "member" and value.value == "len":
        view = _storage(value.children[0])
        if view is not None and view in views:
            # The length itself is a valid endpoint, never a valid index.
            allowed.add((view, dest, -1))
    elif value.kind == "binary" and value.value == "-":
        length, offset = value.children
        if (length.kind == "member" and length.value == "len" and length.children[0].kind == "name"
                and offset.kind == "literal" and type(offset.value) is int and offset.value > 0
                and all(getattr(item.attrs.get("resolved"), "name", None) == "usize"
                        for item in (value, length, offset))):
            view = _storage(length.children[0])
            if view is not None and view in views:
                allowed.add((view, dest, offset.value - 1))
    elif value.kind == "name":
        source = operand(value)
        if source is not None and source != dest:
            if node.kind == "bind":
                allowed.add((("atmost", source), dest, 0))
            for relation, subject, slack, *others in prior:
                if subject != source or others:
                    continue
                if isinstance(relation, tuple) and relation[0] not in {"limit", "lower"}:
                    continue
                allowed.add((relation, dest, slack))
    elif value.kind == "binary" and value.value == "+":
        left, right = map(operand, value.children)
        if None not in (left, right) and dest not in (left, right):
            for relation, first, slack, *others in prior:
                if len(others) == 1 and (first, others[0]) in ((left, right), (right, left)):
                    allowed.add((relation, dest, slack))
    if value.kind == "binary" and value.value in {"+", "-"}:
        allowed |= _shifted(node, value, dest, prior)
    if not allowed.issuperset(claims):
        invalid()


def _shifted(node, value, dest, prior):
    """Bounds on `dest` after a checked `name + c` or `name - c`, read from the typed RHS.

    The replay moves the endpoints of the source name by the literal in the
    program. It never consults the producer that proposed the claim."""
    base, amount = value.children
    if (base.kind != "name" or amount.kind != "literal" or type(amount.value) is not int or amount.value <= 0
            or any(getattr(item.attrs.get("resolved"), "name", None) != "usize" for item in (value, base, amount))):
        return set()
    source = base.attrs.get("binding")
    if source is None or source == dest:
        return set()
    down = value.value == "-"
    allowed = set()
    if down and node.kind == "bind":
        allowed.add((("atmost", source), dest, 0))
    elif node.kind == "bind":
        # A checked `source + c` that did not trap is at least `source`.
        allowed.add((("atmost", dest), source, 0))
    for relation, subject, slack, *others in prior:
        if subject != source or others:
            continue
        if isinstance(relation, tuple):
            tag, endpoint = relation
            if tag in {"limit", "lower"} and slack == 0:
                moved = endpoint - amount.value if down else endpoint + amount.value
                if 0 < moved < 2**64:
                    allowed.add(((tag, moved), dest, 0))
        else:
            # source + slack < length, with dest = source -/+ amount.
            room = slack + amount.value if down else slack - amount.value
            if room >= -1:
                allowed.add((relation, dest, room))
    return allowed


def element(function, index, view, facts, proposal, *, target=None):
    """Validate the final slice-index proposal against the live fact set."""
    witnesses = {view}
    for relation, subject, _, *_ in facts:
        if isinstance(relation, tuple) and relation[0] == "covers":
            witnesses.add(subject)
    if not any(guard_validation.valid_element(facts, view, witness, index, proposal) for witness in witnesses):
        pass_verify.failure("bounds element validation", function, index,
                            "unchecked index has no matching live range evidence", target=target)


def slice_range(function, access, stable_views, facts, *, target=None):
    """Match both endpoints of an omitted C range check to live evidence."""
    base, first, last = access.children
    view = base.attrs.get("binding") if base.kind == "name" else None
    if view not in stable_views or not guard_validation.valid_range(facts, view, first, last):
        pass_verify.failure("bounds range validation", function, access,
                            "unchecked slice range has no ordered and bounded endpoints", target=target)


def array(function, index, size, facts, address_taken, *, target=None):
    """Validate a fixed-array elision against the typed index and live facts."""
    if not guard_validation.valid_array_index(index, size, facts, address_taken):
        pass_verify.failure("bounds array validation", function, index,
                            "unchecked array index has no matching live range evidence", target=target)


def _literal_integer(node):
    if node.kind == "literal" and type(node.value) is int:
        return node.value
    if node.kind == "prefix" and node.value == "-" and len(node.children) == 1:
        child = node.children[0]
        if child.kind == "literal" and type(child.value) is int:
            return -child.value
    return None


def _integer_interval(node):
    """Independent inclusive interval for the arithmetic used by no-trap indices."""
    from crank_lang.integer_types import INTEGER_TYPES

    ty = node.attrs.get("resolved")
    domain = INTEGER_TYPES.get(ty.name) if ty is not None else None
    if domain is None:
        return None
    literal = _literal_integer(node)
    if literal is not None:
        return (literal, literal) if domain.low <= literal <= domain.high else None
    if node.kind != "binary" or len(node.children) != 2:
        return None
    left, right = node.children
    if left.attrs.get("resolved") != ty or right.attrs.get("resolved") != ty:
        return None
    if node.value == "&":
        masks = [arg.value for arg in (left, right)
                 if arg.kind == "literal" and type(arg.value) is int and 0 <= arg.value <= domain.high]
        return (0, min(masks)) if masks else None
    if node.value not in {"+", "-", "*"}:
        return None
    a, b = _integer_interval(left), _integer_interval(right)
    if a is None or b is None:
        return None
    if node.value == "+":
        ends = [x + y for x in a for y in b]
    elif node.value == "-":
        ends = [x - y for x in a for y in b]
    else:
        ends = [x * y for x in a for y in b]
    low, high = min(ends), max(ends)
    return (low, high) if domain.low <= low and high <= domain.high else None


def no_trap_index(function, index, limit, *, facts=None, view=None, target=None):
    """Check a literal or masked interval and, for slices, its length witness."""
    interval = _integer_interval(index)
    length_proven = facts is None or any(
        guard_validation.valid_minimum(facts, view, subject, limit)
        for tag, subject, _, *_ in facts if isinstance(tag, tuple) and tag[0] == "atleast")
    if interval is None or not 0 <= interval[0] <= interval[1] < limit or not length_proven:
        pass_verify.failure("bounds interval validation", function, index,
                            "unchecked index exceeds its independently verified interval or length floor",
                            target=target)


def mask(function, index, size, claimed, declarations):
    """Recover a Direct Wasm mask at the use or from its dominating let."""
    from crank_lang.frontend.frontend import Ty
    from crank_lang.integer_types import INTEGER_TYPES

    origin = index
    if index.kind == "name":
        binding = index.attrs.get("binding")
        declaration = declarations.get(binding)
        origin = None
        if (declaration is not None and declaration.attrs.get("resolved") == Ty("usize")
                and not declaration.attrs.get("mutable") and not declaration.attrs.get("borrow_alias")):
            origin = declaration.children[0]
    interval = None
    if origin is not None and origin.attrs.get("resolved") == Ty("usize"):
        child = origin.children[0] if origin.kind == "cast" and len(origin.children) == 1 else origin
        ty = child.attrs.get("resolved")
        domain = INTEGER_TYPES.get(ty.name) if ty is not None else None
        if domain is not None and not domain.signed and child.kind == "binary" and child.value == "&":
            interval = _integer_interval(child)
    if type(claimed) is not int or interval != (0, claimed) or not 0 <= claimed < size:
        pass_verify.failure("bounds mask validation", function, index,
                            "unchecked masked index has no matching expression or immutable binding",
                            target="direct-wasm")


def counted_range(function, access, count, *, trap_reports, forbidden_sums):
    """Check that the combined C guard preserves the original slice operands."""
    from crank_lang.frontend.frontend import Ty

    _, start, end = access.children
    if (not trap_reports and id(end) not in forbidden_sums and end.kind == "binary"
            and end.value == "+" and len(end.children) == 2 and end.children[1] is count
            and all(part.attrs.get("resolved") == Ty("usize") for part in (end, *end.children))
            and _same_read(start, end.children[0])):
        return
    pass_verify.failure("bounds counted-range validation", function, access,
                        "combined range guard has no matching checked sum and repeated start")


def _same_read(first, second):
    pending = [(first, second)]
    while pending:
        left, right = pending.pop()
        if left.kind != right.kind or left.value != right.value or len(left.children) != len(right.children):
            return False
        if left.attrs.get("resolved") != right.attrs.get("resolved"):
            # A range's start and its occurrence in the sum may infer
            # different integer types for the same nonnegative literal.
            if (left.kind != "literal" or type(left.value) is not int or left.value < 0
                    or _integer_interval(left) is None or _integer_interval(right) is None):
                return False
        if left.kind == "name":
            binding = left.attrs.get("binding")
            if binding is None or binding != right.attrs.get("binding") or left.children:
                return False
        elif left.kind == "literal":
            if left.children:
                return False
        elif left.kind in {"member", "deref"}:
            if len(left.children) != 1:
                return False
            pending.append((left.children[0], right.children[0]))
        else:
            return False
    return True


def repeated_store(function, previous, current, repeated):
    """Reuse a C buffer check only across adjacent scalar stores to the same element."""
    prior = _buffer_store(previous)
    actual = _buffer_store(current)
    if prior is not None and actual is not None:
        previous_base, previous_index, _ = prior
        base, index, access = actual
        if repeated == {id(access)} and _same_read(base, previous_base) and _same_read(index, previous_index):
            return
    pass_verify.failure("bounds repeated-buffer validation", function, current,
                        "unchecked buffer store has no matching preceding scalar store")


def _buffer_store(statement):
    from crank_lang.frontend.frontend import NUMBERS

    if statement is None or statement.kind != "assign" or statement.value != "=" or len(statement.children) != 2:
        return None
    target, value = statement.children
    ty = target.attrs.get("resolved")
    if ty is None or ty.name not in NUMBERS or value.kind not in {"name", "literal"}:
        return None
    while target.kind == "member" and len(target.children) == 1:
        target = target.children[0]
    if target.kind != "index" or len(target.children) != 2:
        return None
    base, index = target.children
    storage = base.attrs.get("resolved")
    if base.kind == "name" and index.kind == "name" and storage is not None and storage.name == "buffer":
        return base, index, target
    return None
