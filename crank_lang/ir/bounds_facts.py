"""Range facts shared by the C and Direct Wasm emitters.

A fact (view, index, k) says `index + k < view.len` holds at the current
point of emission (k = -1 for `index <= view.len`); (("limit", L), index, 0)
says `index < L`, which proves reads of fixed arrays of at least L elements,
and (("lower", L), index, 0) says `index >= L`, which rules out the wrap of
`index - c` for c <= L. Inclusive signed endpoints on a plain name use
(("signed-lower", L), index, 0) and (("signed-upper", H), index, 0). Two facts relate lengths only: (("covers", long), short, 0) says
`short.len <= long.len`, so an index below the short length is below the long
one, and (("atleast", L), view, 0) says `view.len >= L`. (("atmost", j), i, 0) says
`i <= j` for two usize names, which with `j <= s.len` proves `s[i..j]`. A stable view keeps
its length, so nothing withdraws them but the end of their region.
Facts come from dominating guards and lengths:

- a while condition holds at the start of each body iteration;
- an if condition holds in its then-branch and fails in its else-branch;
- past `if c { ...; return }` (or break, continue) the condition was false,
  and past `if c { ... } else { ...; return }` it held;
- past a while loop without a break its condition was false;
- the right operand of `a and b` runs only when `a` held, and of
  `a or b` only when `a` failed;
- a checked read that runs on every path of a statement passed its check;
- past `assert(c)` the condition held, since a false one trapped;
- `i += k` and `i -= k` move the slack of facts about `i`;
- `j = i + c` and `j = i - c` restate the facts about `i` for `j`, moved by c;
- `mut i = s.len` gives `i <= s.len`, and an upper bound survives a
  statement that only lowers `i` by checked usize subtractions.

Only stable views count: immutable slice bindings whose length cannot
change while the function runs. A fact is dropped before any statement
that may write its index, and facts learned inside a nested statement never
outlive it. Everything here is target-neutral: each emitter keeps the facts
in its own state and asks these functions what holds.
"""

from crank_lang.ir import guard_validation, normalized_guards
from crank_lang.ir.guard_validation import SIGNED_ENDPOINTS
from crank_lang.semantics.liveness import expression_children

EXITS = frozenset({"return", "break", "continue"})
USIZE_MAX = 2**64 - 1
# Members that are not stored record fields.
NOT_FIELDS = frozenset({"len", "cap", "capacity"})
# Facts that relate lengths and name no index.
LENGTH_FACTS = frozenset({"covers", "atleast"})


def index_key(item):
    """The fact key of a usize index, else None.

    A usize name keys by its binding. A usize field read `r.f` of a record
    binding keys by (binding, field): a record binding changes only through
    its own name (an assignment, a mut or move lend, a borrow), since a
    mut parameter is an exclusive borrow and a local is reachable only by
    name unless its address is taken, which the emitters check."""
    resolved = item.attrs.get("resolved")
    if resolved is None or resolved.name != "usize":
        return None
    if item.kind == "name":
        return item.attrs.get("binding")
    if item.kind == "member" and item.value not in NOT_FIELDS and item.children:
        base = item.children[0]
        base_type = base.attrs.get("resolved")
        if (base.kind == "name" and base.attrs.get("binding") is not None and base_type is not None
                and base_type.name not in {"slice", "array", "str", "usize"}):
            return base.attrs["binding"], item.value
    return None


class VolatileView:
    """A view whose length may change: a slice or buffer held in a name or in a field of a record name.

    A fact (VolatileView(key), i, k) holds until a statement uses the name as anything
    but the base of an element access or of `.len` (see fact_keys and _changes_view)."""
    __slots__ = ("key",)

    def __init__(self, key):
        self.key = key

    def __eq__(self, other):
        return type(other) is VolatileView and other.key == self.key

    def __hash__(self):
        return hash(("volatile view", self.key))

    def __repr__(self):
        return f"VolatileView({self.key!r})"


class _EveryView:
    """Stands for the views of bound_facts when every name and record field may be one."""

    def __contains__(self, key):
        return key is not None


EVERY_VIEW = _EveryView()
SPECIAL_FACTS = frozenset({"limit", "lower", "covers", "atleast", "atmost"}) | SIGNED_ENDPOINTS


def view_key(base):
    """The key of a view expression: a name's binding, or (binding, field) for a field of a record name."""
    if base.kind == "name":
        return base.attrs.get("binding")
    if base.kind == "member" and base.value not in NOT_FIELDS and base.children:
        record = base.children[0]
        record_type = record.attrs.get("resolved")
        if (record.kind == "name" and record.attrs.get("binding") is not None and record_type is not None
                and record_type.name not in {"slice", "array", "str", "usize", "buffer"}):
            return record.attrs["binding"], base.value
    return None


def length_view(item, views):
    """The key of `v` when `item` is `v.len` and `views` holds it, else None."""
    if item.kind != "member" or item.value != "len" or not item.children:
        return None
    key = view_key(item.children[0])
    return key if key is not None and key in views else None


def _changes_view(key):
    """is_write for _writes: whether one use of a volatile view's name may change the view's length.

    Element accesses and `.len` leave it alone; for a field view so does a
    read of any field of the record as an index base, an index or an
    operand. Every other use (a lend, an assignment, a call argument, a
    loop over it) may change it."""
    whole = not isinstance(key, tuple)

    def is_write(item, parent):
        if parent is None:
            return True
        if not whole and item.kind == "member":
            return not (parent.kind in {"index", "binary"} or (parent.kind == "member" and parent.value == "len"))
        if whole and item.kind == "name":
            return not (parent.children and parent.children[0] is item
                        and (parent.kind == "index" or (parent.kind == "member" and parent.value == "len")))
        return True
    return is_write


def key_binding(key):
    """The binding a fact key reads: the name itself or a field's record."""
    if isinstance(key, VolatileView):
        key = key.key
    return key[0] if isinstance(key, tuple) else key


def _writes(node, key, is_write):
    """Whether `is_write(item, parent)` holds for some use of `key` in `node`.

    A use of a field key is any use of its record binding; a field read
    `r.f` is judged as one item with the member's parent."""
    if isinstance(key, VolatileView):
        # A view changes by other uses than an index does, whatever the caller asks about.
        key = key.key
        is_write = _changes_view(key)
    binding = key_binding(key)
    field = isinstance(key, tuple)
    # Children are pushed in the order they were before (operands, body, else),
    # so uses are judged in the same order; only the per-node generators went.
    pending = [(node, None, None)]
    pop, push = pending.pop, pending.append
    while pending:
        item, parent, grand = pop()
        attrs = item.attrs
        if item.kind == "name" and attrs.get("binding") == binding:
            if field and parent is not None and parent.kind == "member"                     and parent.children and parent.children[0] is item:
                if is_write(parent, grand):
                    return True
            elif is_write(item, parent):
                return True
        for child in expression_children(item):
            push((child, item, parent))
        nested = attrs.get("body")
        if nested:
            for child in nested:
                push((child, item, parent))
        nested = attrs.get("else")
        if nested:
            for child in nested:
                push((child, item, parent))
    return False


def _asked_once(node, may_write_index):
    """`may_write_index` that walks `node` once for each key, however many facts rest on that key.

    The answer for (node, key) depends on nothing a caller changes between
    two questions of one call, so the table lives only as long as that call
    and holds answers about `node` alone. Other nodes are asked as before."""
    answers = {}

    def asked(other, key):
        if other is not node:
            return may_write_index(other, key)
        known = answers.get(key)
        if known is None:
            known = answers[key] = bool(may_write_index(node, key))
        return known
    return asked


def _view_changes(node, view):
    """Whether `node` may change the length of the volatile `view` (see _changes_view)."""
    return _writes(node, view, None)


def _comparison_candidates(root, holds):
    for candidate in normalized_guards.comparisons(root, holds):
        if isinstance(candidate, tuple) and len(candidate) == 5:
            yield candidate


def _comparisons(root, holds):
    for candidate in _comparison_candidates(root, holds):
        if guard_validation.valid_comparison(root, holds, *candidate):
            yield candidate


def _offset_index(item):
    result = normalized_guards.offset_index(item, index_key)
    if isinstance(result, tuple) and len(result) == 2 and guard_validation.valid_offset(item, *result):
        return result
    return None


def bound_facts(node, slice_fields, aliases=None, holds=True):
    """(slice, index, k) binding triples where `node` proves `index + k < slice.len`.

    `node` is taken as true, or as false when `holds` is off. Facts
    follow from comparisons between stable lengths, usize indexes,
    literal offsets and remaining spans. A stable length may be read
    directly or from an immutable snapshot in `aliases`. Signed comparisons
    with literals can also establish endpoints on a plain name.
    A later operand that may write an index invalidates facts about it.
    """
    aliases = aliases or {}

    def usize_name(item):
        return index_key(item) is not None

    def literal(item):
        return item.value if item.kind == "literal" and isinstance(item.value, int) and item.value >= 0 else None

    def view_of(item):
        if item.kind == "name":
            alias = aliases.get(item.attrs.get("binding"))
            if alias is not None and alias[1] is None and alias[0] in slice_fields:
                return alias[0]
        return length_view(item, slice_fields)

    def view_length(item):
        return view_of(item) is not None

    def remaining(item):
        # A plain length snapshot has no index and is handled by view_of.
        if item.kind == "name":
            alias = aliases.get(item.attrs.get("binding"))
            if alias is not None and alias[1] is not None:
                return alias
        if item.kind == "binary" and item.value == "-" and usize_name(item.children[1]):
            view = length_view(item.children[0], slice_fields)
            if view is not None:
                return view, index_key(item.children[1])
        return None

    def compare(low, high, strict):
        # `low < high` (strict) or `low <= high`.
        slack = 0 if strict else 1
        found = set()
        long = view_of(high)
        if long is not None:
            short = view_of(low)
            if short is not None and short != long:
                found.add((("covers", long), short, 0))
            minimum = literal(low)
            if minimum is not None and minimum + 1 - slack > 0:
                found.add((("atleast", minimum + 1 - slack), long, 0))
        index = _offset_index(low)
        if index is not None and long is not None:
            # Even a slice length snapshot may also be used as an index.
            # `i <= s.len` gives k = -1, proving `s[i - c]` once i >= c.
            return found | {(long, index[0], index[1] - slack)}
        if usize_name(high):
            # `L < i` or `j + L < i` with j unsigned: i is at least L + 1.
            floor = literal(low)
            if floor is None and index is not None:
                floor = index[1]
            if floor is None and low.attrs.get("resolved") is not None and low.attrs["resolved"].name == "usize":
                floor = 0
            if floor is not None and floor + 1 - slack > 0:
                found.add((("lower", floor + 1 - slack), index_key(high), 0))
        if index is not None and literal(high) is not None and literal(high) + slack > index[1]:
            # `i + k < L` bounds `i` itself: a fixed array of at least that
            # many elements needs no check (see proven_array_index).
            return found | {(("limit", literal(high) + slack - index[1]), index[0], 0)}
        span = remaining(high)
        if span is not None and literal(low) is not None and literal(low) >= slack:
            return found | {(span[0], span[1], literal(low) - slack)}
        if span is not None and index is not None:
            # `j + k < s.len - i` with i unsigned: j + i + k < s.len, kept as
            # (s, j, k, i), which also gives j + k < s.len (see sum_fact).
            return found | {(span[0], index[0], index[1] - slack, span[1])}
        return found

    facts = set()
    for candidate in _comparison_candidates(node, holds):
        if not guard_validation.valid_comparison(node, holds, *candidate):
            endpoint = guard_validation.signed_endpoint(node, holds, *candidate)
            if endpoint is not None:
                facts.add(endpoint)
            continue
        item, truth, left, relation, right = candidate
        if truth and "index_floor" in item.attrs and index_key(left) is not None:
            # for i in L..b: i starts at L and only the loop's step changes it, upwards.
            facts.add((("lower", item.attrs["index_floor"]), index_key(left), 0))
        if relation in {"<", "<="}:
            facts |= compare(left, right, relation == "<")
        elif relation == "==" and (view_length(left) or view_length(right)):
            facts |= compare(left, right, False) | compare(right, left, False)
        elif relation == "!=":
            # `s.len != 0`, or a false `s.len == 0`: an unsigned length is then at least 1.
            for length, other in ((left, right), (right, left)):
                if view_length(length) and literal(other) == 0:
                    facts.add((("atleast", 1), view_of(length), 0))
    if not facts:
        return facts
    # A later operand of the same condition may still move the index.
    moved = _asked_once(node, may_write)
    return {fact for fact in facts if not any(moved(node, key) for key in fact_keys(fact))}


def guard_alias(node, views, aliases, address_taken):
    """Recognize immutable usize copies of a stable length or checked remaining span.

    The absent index in (view, None) means the binding equals the length.
    For (view, index), later writes to index invalidate the alias.
    """
    binding = node.attrs.get("binding")
    resolved = node.attrs.get("resolved")
    if (node.kind != "bind" or binding is None or binding in address_taken or not node.children
            or node.attrs.get("mutable") or node.attrs.get("borrow_alias")
            or resolved is None or resolved.name != "usize"):
        return None
    value = node.children[0]
    view = length_view(value, views)
    if view is not None:
        return view, None
    if value.kind == "name":
        alias = aliases.get(value.attrs.get("binding"))
        return alias if alias is not None and alias[1] is None and alias[0] in views else None
    if value.kind == "binary" and value.value == "-":
        length, index = value.children
        view, key = length_view(length, views), index_key(index)
        if view is not None and index.kind == "name" and key is not None:
            return view, key
    return None


def retained_guard_aliases(aliases, statement, may_write_index):
    """A stable length alias lasts, while an index move can stale a span."""
    return {binding: alias for binding, alias in aliases.items()
            if alias[1] is None or not may_write_index(statement, alias[1])}


def sure_indexes(statement):
    """Ids of `s[i]` reads the statement evaluates on every path before its body.

    Only a usize name indexing a named view counts, reached through operators
    that always evaluate their operands (the left side alone of and/or), and
    only when no part of the evaluated expression may write the index."""
    roots = statement.children[:1] if statement.kind in {"if", "while"} else (
        statement.children if statement.kind in {"bind", "assign", "expr", "return"} else ())
    found, pending, written = set(), list(roots), {}
    while pending:
        item = pending.pop()
        if item.kind == "index":
            source, index = item.children
            if (source.kind == "name" and "binding" in source.attrs and index.kind == "name"
                    and "binding" in index.attrs and index.attrs["resolved"].name == "usize"):
                binding = index.attrs["binding"]
                moved = written.get(binding)
                if moved is None:
                    moved = written[binding] = any(may_write(root, binding) for root in roots)
                if not moved:
                    found.add(id(item))
        elif item.kind == "binary":
            pending.extend(item.children[:1] if item.value in {"and", "or"} else item.children)
        elif item.kind == "cast" or (item.kind == "prefix" and item.value in {"-", "!", "not"}):
            pending.extend(item.children)
    return found


def refuted_indexes(condition, statement, slice_fields):
    """(slice, index, 0) facts that hold once `condition` evaluated to false.

    A false `a or b or c` evaluated every disjunct, so an index check that a
    disjunct always runs has passed. Only a usize name indexing a stable view
    counts, and only when the statement cannot write the index."""
    disjuncts, pending = [], [condition]
    while pending:
        item = pending.pop()
        if item.kind == "binary" and item.value == "or":
            pending.extend(item.children)
        else:
            disjuncts.append(item)
    facts = set()
    moved = _asked_once(statement, may_write)
    while disjuncts:
        item = disjuncts.pop()
        if item.kind == "index":
            source, index = item.children
            if (source.kind == "name" and source.attrs.get("binding") in slice_fields and index.kind == "name"
                    and "binding" in index.attrs and index.attrs["resolved"].name == "usize"
                    and not moved(statement, index.attrs["binding"])):
                facts.add((source.attrs["binding"], index.attrs["binding"], 0))
        elif item.kind == "binary":
            disjuncts.extend(item.children[:1] if item.value in {"and", "or"} else item.children)
        elif item.kind == "cast" or (item.kind == "prefix" and item.value in {"-", "!", "not"}):
            disjuncts.extend(item.children)
    return facts


def may_write(node, binding):
    """Whether `binding` (a fact key) appears anywhere other than as a plain read.

    Reads are an index operand or a binary operand; every other use (an
    assignment target, a call argument, a borrow) may change it.
    """
    def is_write(item, parent):
        return not (parent is not None and parent.kind in {"index", "binary"}
                    and (parent.kind != "index" or parent.children[1] is item))
    return _writes(node, binding, is_write)


# Parents under which a usize name is only read. A call argument is a copy
# unless it is lent with mut/move/ref (a prefix node) or bound to a
# readonly parameter (then the binding is address-taken and never holds a
# fact).
READING_PARENTS = frozenset({"index", "binary", "call", "return", "cast", "if", "while", "expr"})
READING_PREFIXES = frozenset({"-", "!", "not"})


def may_write_wide_use(item, parent):
    """Whether one use `item` under `parent` may write it (see may_write_wide)."""
    if parent is None:
        return True
    if parent.kind == "assign":
        return parent.children[0] is item
    if parent.kind == "bind":
        return bool(parent.attrs.get("borrow_alias"))
    if parent.kind == "prefix":
        return parent.value not in READING_PREFIXES
    if parent.kind == "slice":
        # The bounds of `s[a..b]` are read; the sliced value may be lent on.
        return parent.children[0] is item
    return parent.kind not in READING_PARENTS


def may_write_wide(node, binding):
    """Whether `binding` (a fact key) appears in `node` anywhere but as a plain read.

    Wider than may_write: a let initializer, an assignment's right side and
    a by-value call argument also only read. Unknown parents count as writes."""
    return _writes(node, binding, may_write_wide_use)


def descriptor_untouched(fn, binding, functions=None, *, read_iteration=False):
    """Whether every use of the slice `binding` in `fn` is an element access or `.len`.

    With read_iteration, also allow for loops reading elements by value.
    Then its descriptor never changes during the call, even for a mutable
    parameter, whose elements alone may be written. With `functions`, the
    slice may also be an argument of a call of one of them: the callee has a
    descriptor of its own, and rebinding it leaves this one as it was
    (SPEC "Rebinding a mutable slice parameter")."""
    pending = [(node, None, None) for node in fn.children]
    pop, push = pending.pop, pending.append
    while pending:
        item, parent, outer = pop()
        if item.kind == "name" and item.attrs.get("binding") == binding:
            lent = parent is not None and parent.kind == "prefix" and parent.value == "mut" and len(parent.children) == 1
            call = outer if lent else parent
            passed = (functions is not None and call is not None and call.kind == "call" and call.attrs.get("callee") in functions
                      and any(child is (parent if lent else item) for child in call.children[1:]))
            iteration = (read_iteration and parent is not None and parent.kind == "for"
                         and not parent.attrs["mutable"] and not parent.attrs.get("borrow_alias"))
            if not passed and not (parent is not None and parent.children and parent.children[0] is item
                                   and (iteration or parent.kind == "index" or (parent.kind == "member" and parent.value == "len"))):
                return False
        for child in expression_children(item):
            push((child, item, parent))
        nested = item.attrs.get("body")
        if nested:
            for child in nested:
                push((child, item, parent))
        nested = item.attrs.get("else")
        if nested:
            for child in nested:
                push((child, item, parent))
    return True


def jumps_to(body, kind, label):
    """Whether a `kind` (break or continue) in `body` targets the loop that owns it, labelled `label`.

    Without a name it targets the innermost loop, so inside a nested loop only
    one that names `label` leaves this one."""
    pending = [(item, False) for item in body]
    while pending:
        item, nested = pending.pop()
        if item.kind == kind and (item.value == label if item.value is not None else not nested):
            return True
        nested = nested or item.kind in {"while", "for"}
        pending.extend((child, nested) for child in item.attrs.get("body", ()))
        pending.extend((child, nested) for child in item.attrs.get("else", ()))
    return False


def defers(body):
    """Whether `body` defers a call, which runs after its last statement."""
    pending = list(body)
    while pending:
        item = pending.pop()
        if item.kind == "defer":
            return True
        pending.extend(item.attrs.get("body", ()))
        pending.extend(item.attrs.get("else", ()))
    return False


def loop_invariant_facts(loop, entry, body_end, may_write_index):
    proposed = _loop_candidates(loop, entry, body_end, may_write_index)
    return guard_validation.validated_invariants(loop, entry, body_end, proposed)


def _loop_candidates(loop, entry, body_end, may_write_index):
    """Length facts on an index the while `loop` writes that hold after it.

    The condition is tested after entry and after each run of the body to
    its end; without break, continue or defer nothing else reaches it. When
    `(s, i, a)` holds at entry and `(s, i, b)` at the body's end, `(s, i,
    min(a, b))` holds at every test, so also past the loop. A condition
    that may write `i` proves nothing."""
    body = loop.attrs.get("body") or ()
    label = loop.attrs.get("label")
    if jumps_to(body, "break", label) or jumps_to(body, "continue", label) or defers(body):
        return frozenset()
    condition = loop.children[0]

    def best(facts):
        found = {}
        for fact in facts:
            if len(fact) != 3 or isinstance(fact[0], (tuple, VolatileView)):
                continue
            key = (fact[0], fact[1])
            found[key] = max(found.get(key, fact[2]), fact[2])
        return found
    at_end = best(body_end)
    result = set()
    in_loop, in_condition = _asked_once(loop, may_write_index), _asked_once(condition, may_write_index)
    for (view, key), slack in best(entry).items():
        if (view, key) in at_end and in_loop(loop, key) and not in_condition(condition, key):
            result.add((view, key, min(slack, at_end[(view, key)])))
    return frozenset(result)


def may_write_index(node, binding, address_taken):
    """may_write_wide, and every use of an address-taken binding counts as a write."""
    return key_binding(binding) in address_taken or may_write_wide(node, binding)


def offset_name(index):
    """(index node, k, key) when `index` is a usize `i` or `i + k` with k >= 0, else None.

    `i` is a name or a record field (see index_key)."""
    if index.kind == "binary" and index.value == "+" and index.children[1].kind == "literal"             and type(index.children[1].value) is int:
        name, offset = index.children[0], index.children[1].value
    else:
        name, offset = index, 0
    if offset < 0 or name.kind not in {"name", "member"}:
        return None
    key = index_key(name)
    if key is None:
        return None
    return name, offset, key


def fact_keys(fact):
    """The index keys `fact` rests on: its index, and for a sum fact the second addend.

    A fact about lengths rests on none: the length of a stable view never changes."""
    if isinstance(fact[0], VolatileView):
        return fact[1:2] + fact[3:] + (fact[0],)
    if isinstance(fact[0], tuple) and fact[0][0] in LENGTH_FACTS:
        return ()
    if is_order(fact):
        return fact[1], fact[0][1]
    return fact[1:2] + fact[3:]


def fact_written(fact, node, may_write_index):
    """Whether `node` may write a key `fact` rests on."""
    return any(may_write_index(node, key) for key in fact_keys(fact))


def fact_survives(fact, node, may_write_index, address_taken):
    """Whether `fact` still holds after `node`.

    Each key must stay unwritten, or, for an upper bound, only be lowered
    (see only_lowers). For `i <= j`, `i` may only be lowered and `j` only raised."""
    if isinstance(fact[0], tuple) and fact[0][0] in SIGNED_ENDPOINTS:
        return not fact_written(fact, node, may_write_index)

    def keeps(key):
        if not may_write_index(node, key):
            return True
        raises = is_floor(fact) or (is_order(fact) and key == fact[0][1])
        return only_raises(node, key, address_taken) if raises else only_lowers(node, key, address_taken)
    return all(keeps(key) for key in fact_keys(fact))


def sum_fact(node, proven):
    """(view, x, k) when `node` sets x to `a + b` under a sum fact (view, a, k, b).

    From `a + b + k < view.len`, the new x satisfies `x + k < view.len`;
    the addition is checked, so a wrapped sum traps first."""
    if node.kind == "bind" and node.children and "binding" in node.attrs and not node.attrs.get("borrow_alias"):
        target, value = node.attrs["binding"], node.children[0]
    elif node.kind == "assign" and node.value == "=" and node.children[0].kind == "name":
        target, value = node.children[0].attrs.get("binding"), node.children[1]
    else:
        return None
    if target is None or value.kind != "binary" or value.value != "+":
        return None
    keys = [index_key(item) for item in value.children]
    if None in keys or target in keys:
        return None
    for fact in proven:
        if len(fact) > 3 and {fact[1], fact[3]} == set(keys):
            return fact[0], target, fact[2]
    return None


def is_order(fact):
    """Whether `fact` is `i <= j` between two usize names."""
    return isinstance(fact[0], tuple) and fact[0][0] == "atmost"


def is_floor(fact):
    """Whether `fact` is a lower bound `index >= L`."""
    return isinstance(fact[0], tuple) and fact[0][0] == "lower"


def only_lowers(node, key, address_taken):
    """Whether every write of the usize name `key` in `node` is a checked `key -= x`.

    A usize subtraction either lowers the value or traps, so an upper
    bound on `key` (a length or limit fact) survives `node`."""
    if isinstance(key, (tuple, VolatileView)) or key in address_taken:
        return False

    def is_write(item, parent):
        if (parent is not None and parent.kind == "assign" and parent.value == "-="
                and parent.children[0] is item and item.attrs.get("resolved") is not None
                and item.attrs["resolved"].name == "usize"):
            return False
        return may_write_wide_use(item, parent)
    return not _writes(node, key, is_write)


def copy_facts(node, proven, blocked=()):
    """The facts of `i` restated for `j` when `node` is `let j = i`, `mut j = i` or `j = i`.

    Right after the copy both usize names hold one value, so an upper bound
    `i + k < view.len`, a limit `i < L` and a floor `i >= L` hold for `j`
    too. Each new fact rests on `j` alone: a later write of `i` leaves it
    true, a write of `j` drops it like any other fact. `proven` is what held
    before `node` and still holds after it. A bind also gives `j <= i`, which
    lasts while `j` is only lowered and `i` only raised (see fact_survives),
    so `s[j..i]` past `while i < s.len and c { i += 1 }` needs no check.

    `j = i - c` and `j = i + c` with a literal c >= 1 shift the same facts:
    `i + k < view.len` gives `j + (k + c) < view.len` after the subtraction
    and `j + (k - c) < view.len` after the addition. Both operations are
    checked, so one that would wrap traps before the fact is used."""
    if node.kind == "bind" and node.children and "binding" in node.attrs and not node.attrs.get("borrow_alias"):
        target, value = node.attrs["binding"], node.children[0]
    elif node.kind == "assign" and node.value == "=" and node.children[0].kind == "name":
        target, value = node.children[0].attrs.get("binding"), node.children[1]
    else:
        return frozenset()
    if target is None or not proven or target in blocked:
        return frozenset()
    shift = 0
    if value.kind == "binary" and value.value in {"+", "-"}:
        base, amount = value.children
        if (amount.kind != "literal" or type(amount.value) is not int or amount.value <= 0
                or any(getattr(item.attrs.get("resolved"), "name", None) != "usize"
                       for item in (value, base, amount))):
            return frozenset()
        shift = amount.value if value.value == "+" else -amount.value
        value = base
    if value.kind != "name":
        return frozenset()
    source = index_key(value)
    if source is None or isinstance(source, tuple) or source == target:
        return frozenset()
    resolved = node.attrs.get("resolved") if node.kind == "bind" else node.children[0].attrs.get("resolved")
    if resolved is None or resolved.name != "usize":
        return frozenset()
    copied = set()
    for fact in proven:
        if len(fact) != 3 or fact[1] != source:
            continue
        if not isinstance(fact[0], tuple):
            # A slack of -1 still says `j <= view.len`; below that nothing is known.
            if fact[2] - shift >= -1:
                copied.add((fact[0], target, fact[2] - shift))
        elif fact[0][0] in {"limit", "lower"}:
            # Keep the shifted literal representable; zero bounds say nothing.
            if 0 < fact[0][1] + shift <= USIZE_MAX or not shift:
                copied.add(((fact[0][0], fact[0][1] + shift), target, fact[2]))
    copied = frozenset(copied)
    if node.kind == "bind" and shift <= 0:
        copied = copied | {(("atmost", source), target, 0)}
    elif node.kind == "bind" and source not in blocked and any(not isinstance(fact[0], (tuple, VolatileView)) for fact in copied):
        # `let end = at + c` under `at + k < s.len`: the checked addition
        # either trapped or left `at <= end`, so `s[at..end]` needs only the
        # copied `end <= s.len`. The order fact names `at` as its subject, as
        # the range rules read it, and rests on both names (see fact_survives).
        # It is given only beside a copied length bound on `end`: a source
        # whose address is taken has no surviving bound to copy.
        return copied | {(("atmost", target), source, 0)}
    return copied


def only_raises(node, key, address_taken):
    """Whether every write of the usize name `key` in `node` is a checked `key += x`.

    A usize addition either raises the value or traps, so a floor
    `key >= L` survives `node`."""
    if isinstance(key, (tuple, VolatileView)) or key in address_taken:
        return False

    def is_write(item, parent):
        if (parent is not None and parent.kind == "assign" and parent.value == "+="
                and parent.children[0] is item and item.attrs.get("resolved") is not None
                and item.attrs["resolved"].name == "usize"):
            return False
        return may_write_wide_use(item, parent)
    return not _writes(node, key, is_write)


def floor_fact(node):
    """(("lower", L), i, 0) when `node` is `let i = L`, `mut i = L` or `i = L` with a usize `i` and a literal L >= 1."""
    if node.kind == "bind" and node.children and "binding" in node.attrs and not node.attrs.get("borrow_alias"):
        target, value, resolved = node.attrs["binding"], node.children[0], node.attrs.get("resolved")
    elif node.kind == "assign" and node.value == "=" and node.children[0].kind == "name":
        target, value, resolved = node.children[0].attrs.get("binding"), node.children[1], node.children[0].attrs.get("resolved")
    else:
        return None
    if (target is None or resolved is None or resolved.name != "usize" or value.kind != "literal"
            or type(value.value) is not int or value.value < 1):
        return None
    return ("lower", value.value), target, 0


def length_fact(node, views):
    """A stable length or a checked distance back from it, assigned to a named index.

    Once `i = s.len - k` succeeds, `i + (k - 1) < s.len`. The subtraction
    itself must still trap for a short input. The bare length gives only
    an endpoint proof. Require a positive literal for subtraction.
    """
    if node.kind == "bind" and node.children and "binding" in node.attrs and not node.attrs.get("borrow_alias"):
        target, value = node.attrs["binding"], node.children[0]
    elif node.kind == "assign" and node.value == "=" and node.children[0].kind == "name":
        target, value = node.children[0].attrs.get("binding"), node.children[1]
    else:
        return None
    slack = -1
    if value.kind == "binary" and value.value == "-":
        length, count = value.children
        if (count.kind != "literal" or type(count.value) is not int or count.value <= 0
                or any(getattr(item.attrs.get("resolved"), "name", None) != "usize"
                       for item in (value, length, count))):
            return None
        value, slack = length, count.value - 1
    if (target is None or value.kind != "member" or value.value != "len" or value.children[0].kind != "name"
            or value.children[0].attrs.get("binding") not in views):
        return None
    return value.children[0].attrs["binding"], target, slack


def shorter_views(proven, view):
    """`view` and every view that a covers fact proves to be no longer."""
    found, pending = [view], [view]
    while pending:
        long = pending.pop()
        for fact in proven:
            if fact[0] == ("covers", long) and fact[1] not in found:
                found.append(fact[1])
                pending.append(fact[1])
    return found


def view_index_proven(proven, view, index):
    """(index node, k) when a fact puts `index` below `view`'s length.

    An index below the length of a view that is no longer is below it too."""
    if not proven:
        return None
    for shorter in shorter_views(proven, view):
        found = _view_index_proven(proven, shorter, index)
        if found is not None and guard_validation.valid_element(proven, view, shorter, index, found):
            return found
    return None


def minimum_view_length(proven, view):
    """Include lower bounds on any view proven no longer than this one."""
    if not proven:
        return 0
    best = 0
    for shorter in shorter_views(proven, view):
        length = _direct_minimum_length(proven, shorter)
        if guard_validation.valid_minimum(proven, view, shorter, length):
            best = max(best, length)
    return best


def _direct_minimum_length(proven, view):
    """Lower bound on this view's length from dominating literal comparisons."""
    return max((fact[0][1] for fact in proven if isinstance(fact[0], tuple) and fact[0][0] == "atleast" and fact[1] == view),
               default=0)


def _view_index_proven(proven, view, index):
    """(name node, k) when a fact puts `index` (`i`, `i + k` or `i - c`) below `view`'s length.

    The fact is `i + j < view.len` with `j >= k`, so `i + k` neither
    overflows nor reaches the length. For `i - c` (k = -c) a fact
    `i >= L` with L >= c also rules out the wrap of the subtraction. A literal, or
    `i + k` under `i < L`, is below a length known to be large enough."""
    if index.kind == "literal":
        return (index, 0) if type(index.value) is int and 0 <= index.value < _direct_minimum_length(proven, view) else None
    if (index.kind == "binary" and index.value == "-" and index.children[1].kind == "literal"
            and type(index.children[1].value) is int and index.children[1].value > 0):
        name, drop = index.children[0], index.children[1].value
        key = index_key(name) if name.kind in {"name", "member"} else None
        if (key is not None
                and any(is_floor(fact) and fact[0][1] >= drop and fact[1] == key for fact in proven)
                and any(fact[0] == view and fact[1] == key and fact[2] >= -drop for fact in proven)):
            return name, -drop
        return None
    parsed = offset_name(index)
    if parsed is None:
        return None
    if any(fact[0] == view and fact[1] == parsed[2] and fact[2] >= parsed[1] for fact in proven):
        return parsed[:2]
    least = _direct_minimum_length(proven, view)
    if least and any(fact[0][0] == "limit" and fact[1] == parsed[2] and fact[0][1] + parsed[1] <= least
                     for fact in proven if isinstance(fact[0], tuple)):
        return parsed[:2]
    return None


def range_proven(proven, view, start, end):
    return (_range_candidate(proven, view, start, end)
            and guard_validation.valid_range(proven, view, start, end))


def _range_candidate(proven, view, start, end):
    """Whether `view[start..end]` is in range: a fact gives `end <= view.len`, and `start` is 0, `end` or below it."""
    if not proven or end.kind not in {"name", "member"}:
        return False
    high = index_key(end)
    if high is None or not any(len(fact) >= 3 and fact[0] == view and fact[1] == high and fact[2] >= -1
                               for fact in proven):
        return False
    if start.kind == "literal":
        return start.value == 0
    low = index_key(start) if start.kind in {"name", "member"} else None
    return low is not None and (low == high or (("atmost", high), low, 0) in proven)


def array_index_proven(proven, index, size, address_taken):
    return ((index.kind == "cast" or _array_candidate(proven, index, size, address_taken))
            and guard_validation.valid_array_index(index, size, proven, address_taken))


def _array_candidate(proven, index, size, address_taken):
    """True when `index` is below a fixed array's `size`.

    A literal below the size, or a usize `i` or `i + k` with a fact
    `i < L` such that L + k <= size."""
    if index.kind == "literal":
        return type(index.value) is int and 0 <= index.value < size
    parsed = offset_name(index)
    if parsed is None or not proven:
        return False
    binding = parsed[2]
    if key_binding(binding) in address_taken:
        return False
    return any(isinstance(fact[0], tuple) and fact[0][0] == "limit" and fact[1] == binding
               and fact[0][1] + parsed[1] <= size for fact in proven)


def exact_step(n, proven):
    return _step_candidate(n, proven) and guard_validation.valid_step(n, proven, VolatileView)


def _step_candidate(n, proven):
    """True when `n` is `i += k` and a fact makes `i + k` fit a usize.

    Every length stays below 2**63 (backend_access), so under `i + j < len`
    a step k <= j + 2 fits: `i + k <= len + 1 <= 2**63`. Under `i < L` a step
    of 1 fits when L itself does: `i <= 18446744073709551615` gives L = 2**64
    and proves nothing."""
    if not (n.kind == "assign" and n.value == "+=" and proven):
        return False
    target, step = n.children
    binding = index_key(target) if target.kind in {"name", "member"} else None
    if binding is None or step.kind != "literal" or type(step.value) is not int:
        return False
    for fact in proven:
        if fact[1] != binding:
            continue
        if not isinstance(fact[0], tuple):
            if 0 <= step.value <= fact[2] + 2:
                return True
        elif fact[0][0] == "limit" and 0 <= step.value <= 1 and fact[0][1] <= USIZE_MAX:
            return True
    return False


def stepped_facts(n, proven, address_taken):
    """Facts that still hold after `n` when it is `i += k` or `i -= k`.

    From `i + j < len`: after `i += k` with k <= j, `i + (j - k) < len`;
    after `i -= k`, `i + (j + k) < len`. Both steps are checked, so a
    step that wraps traps before the fact is used."""
    if not (n.kind == "assign" and n.value in {"+=", "-="} and proven):
        return frozenset()
    target, step = n.children
    binding = index_key(target) if target.kind in {"name", "member"} else None
    if binding is None or step.kind != "literal" or type(step.value) is not int or step.value < 0:
        return frozenset()
    if key_binding(binding) in address_taken:
        return frozenset()
    k = step.value
    facts = set()
    for view, index, j, *_ in proven:
        if index != binding:
            continue
        if isinstance(view, tuple) and view[0] == "lower":
            # `i >= L` survives a step up and moves down with a step down.
            if n.value == "+=":
                facts.add((view, index, j))
            elif view[1] > k:
                facts.add((("lower", view[1] - k), index, j))
        elif isinstance(view, tuple):
            # `i < L` survives a step down, or a zero step.
            if n.value == "-=" or k == 0:
                facts.add((view, index, j))
        elif n.value == "+=":
            # j - k = -1 still says something: `i <= len`.
            if j - k >= -1:
                facts.add((view, index, j - k))
        else:
            facts.add((view, index, j + k))
    return frozenset(facts)


def guarded_step_facts(n, proven, views, remaining, address_taken):
    """Facts on `i` after `if c { i += k }`: no else, the step the only statement, `c` only reading `i`.

    Before it `i + b < len`. When `c` is false `i` is as it was. When it is
    true its guard may give `i + g < len`, so after the checked step
    `i + (max(b, g) - k) < len`. Either way `i + min(b, max(b, g) - k) < len`."""
    body = n.attrs.get("body") or ()
    if n.kind != "if" or n.attrs.get("match_scope") or n.attrs.get("else") or len(body) != 1 or not proven:
        return frozenset()
    step = body[0]
    if not (step.kind == "assign" and step.value == "+=" and step.children[0].kind == "name"):
        return frozenset()
    target, amount = step.children
    key = index_key(target)
    if (key is None or isinstance(key, tuple) or key in address_taken or amount.kind != "literal"
            or type(amount.value) is not int or amount.value < 0):
        return frozenset()
    condition = n.children[0]
    if may_write_wide(condition, key):
        return frozenset()
    guard = bound_facts(condition, views, remaining)
    result = set()
    changed = _asked_once(n, _view_changes)
    for fact in proven:
        if len(fact) != 3 or isinstance(fact[0], tuple) or fact[1] != key:
            continue
        if isinstance(fact[0], VolatileView) and changed(n, fact[0]):
            continue
        inside = max([fact[2]] + [found[2] for found in guard
                                  if len(found) == 3 and found[0] == fact[0] and found[1] == key])
        after = min(fact[2], inside - amount.value)
        if after >= -1:
            result.add((fact[0], key, after))
    return frozenset(result)


def transitive_facts(condition, proven):
    """Facts on `i` when a true `condition` compares it with a usize name `j` that `proven` bounds.

    `i + k < j` and `j + m < view.len` give `i + (k + m + 1) < view.len`
    (`<=` gives one less). `proven` must hold where the comparison is
    evaluated. The new fact rests on `i` alone: both held at one moment, and
    the length of a stable view does not change. A condition that uses `i`
    or `j` as anything but a plain read proves nothing."""
    if not proven:
        return frozenset()
    facts = set()
    moved = _asked_once(condition, may_write)
    for _, _, low, relation, high in _comparisons(condition, True):
        if relation not in {"<", "<="}:
            continue
        slack = 0 if relation == "<" else 1
        upper = index_key(high) if high.kind == "name" else None
        parsed = offset_name(low)
        if upper is None or isinstance(upper, tuple) or parsed is None or parsed[2] == upper:
            continue
        if not guard_validation.valid_offset(low, parsed[2], parsed[1]):
            continue
        if moved(condition, upper) or moved(condition, parsed[2]):
            continue
        for fact in proven:
            if len(fact) == 3 and not isinstance(fact[0], tuple) and fact[1] == upper:
                bound = parsed[1] + fact[2] + 1 - slack
                if bound >= -1:
                    facts.add((fact[0], parsed[2], bound))
    return frozenset(facts)


def readonly_records(fn):
    """Bindings of the read-only (ref) parameters of `fn` that it never borrows again nor takes a pointer to.

    Nothing changes such a record while the function runs, though passing it
    on to a callee counts as taking its address for the index facts."""
    found = {p.attrs["binding"] for p in fn.attrs["params"] if p.attrs.get("readonly")}
    pending = list(fn.children)
    while pending and found:
        node = pending.pop()
        target = None
        if node.kind == "prefix" and node.value in {"mut", "move", "ref"}:
            target = node.children[0]
        elif node.kind == "cast" and "raw_source" in node.attrs:
            target = node.children[0]
        while target is not None and target.kind in {"member", "index"}:
            target = target.children[0]
        if target is not None and target.kind == "name":
            found.discard(target.attrs.get("binding"))
        pending.extend(expression_children(node))
        pending.extend(node.attrs.get("body", ()))
        pending.extend(node.attrs.get("else", ()))
    return frozenset(found)


def _volatile(facts, node, stable, address_taken):
    """The plain upper bounds of `facts` over views outside `stable`, as volatile facts `node` leaves true."""
    found = set()
    changed = _asked_once(node, _view_changes)
    for fact in facts:
        view = fact[0]
        if len(fact) != 3 or view is None or isinstance(view, VolatileView):
            continue
        if isinstance(view, tuple) and view[0] in SPECIAL_FACTS:
            continue
        if view in stable or key_binding(view) in address_taken:
            continue
        view = VolatileView(view)
        if not changed(node, view):
            found.add((view, fact[1], fact[2]))
    return frozenset(found)


def _names_volatile_view(condition, stable, address_taken):
    """Whether `condition` reads `v.len` or indexes a name `v` with `v` a view outside `stable`.

    Only such a condition gives _volatile a fact, so the others skip bound_facts over every view."""
    pending = [condition]
    while pending:
        item = pending.pop()
        key = None
        if item.kind == "member" and item.value == "len" and item.children:
            key = view_key(item.children[0])
        elif item.kind == "index" and item.children and item.children[0].kind == "name":
            key = item.children[0].attrs.get("binding")
        if key is not None and key not in stable and key_binding(key) not in address_taken:
            return True
        pending.extend(expression_children(item))
    return False


def volatile_guard_facts(condition, stable, address_taken, holds=True):
    """bound_facts over views whose length may change: names and record fields outside `stable`.

    The condition must use the view only for its elements and `.len`, so
    the length it compared is the length where it has just held."""
    if not _names_volatile_view(condition, stable, address_taken):
        return frozenset()
    return _volatile(bound_facts(condition, EVERY_VIEW, None, holds), condition, stable, address_taken)


def volatile_facts_after_statement(n, stable, address_taken, may_write_index):
    """facts_after_statement over views whose length may change, for a statement that leaves the view alone."""
    # facts_after_statement learns only from the condition of a while, an if or an assert.
    if n.kind not in {"while", "if", "expr"} or not n.children:
        return frozenset()
    if not _names_volatile_view(n.children[0], stable, address_taken):
        return frozenset()
    return _volatile(facts_after_statement(n, frozenset(), EVERY_VIEW, {}, may_write_index), n, stable, address_taken)


def branch_facts(statement, views, remaining, holds):
    """Facts for the then-branch (holds) or else-branch of the if `statement`."""
    condition = statement.children[0]
    facts = bound_facts(condition, views, remaining, holds=holds)
    if not holds:
        facts |= refuted_indexes(condition, statement, views)
    return frozenset(facts)


def facts_after_statement(n, kept, views, remaining, may_write_index):
    """Facts that hold right after `n`, given `kept` held before it and through it.

    `may_write_index(node, binding)` says whether `node` may write an index."""
    body = n.attrs.get("body") or ()
    otherwise = n.attrs.get("else") or ()
    if n.kind == "while" and not jumps_to(body, "break", n.attrs.get("label")):
        # Without a break the loop ends only when its condition fails, and
        # nothing runs between that test and the next statement.
        condition = n.children[0]
        extra = refuted_indexes(condition, n, views) | bound_facts(condition, views, remaining, holds=False)
        if extra and guard_validation.reaches_loop_test(n, require_fallthrough=False):
            return frozenset(kept) | extra
        return frozenset(kept)
    if n.kind == "expr" and n.children[0].kind == "call" and n.children[0].children[0].value == "assert":
        # Only a true condition continues; its operands were evaluated once.
        return frozenset(kept) | bound_facts(n.children[0].children[1], views, remaining)
    if n.kind != "if" or n.attrs.get("match_scope"):
        return frozenset(kept)
    condition = n.children[0]
    if body and body[-1].kind in EXITS:
        # Control reaches past `if c { ...; return }` only when c was false:
        # through no else, or through an else that wrote nothing the facts name.
        learned = refuted_indexes(condition, n, views) | bound_facts(condition, views, remaining, holds=False)
        if otherwise and learned:
            asked = _asked_once(n, may_write_index)
            learned = {fact for fact in learned if not fact_written(fact, n, asked)}
        return frozenset(kept) | frozenset(learned)
    if otherwise and otherwise[-1].kind in EXITS:
        # Past `if c { ... } else { ...; return }` c held, unless the
        # then-branch wrote the index.
        asked = _asked_once(n, may_write_index)
        return frozenset(kept) | frozenset(fact for fact in bound_facts(condition, views, remaining)
                                           if not fact_written(fact, n, asked))
    return frozenset(kept)


def _contains_return(node):
    pending = [node]
    while pending:
        item = pending.pop()
        if item.kind == "return":
            return True
        pending.extend(item.attrs.get("body", ()))
        pending.extend(item.attrs.get("else", ()))
    return False


def _below_length(value, view, proven):
    """Whether the usize `value` is below `view.len` where it is evaluated."""
    if view_index_proven(proven, view, value) is not None:
        return True
    # `view.len - k` with k >= 1: the checked subtraction traps when it
    # would wrap, so a value that exists is below the length.
    return (value.kind == "binary" and value.value == "-" and value.children[0].kind == "member"
            and value.children[0].value == "len" and value.children[0].children[0].kind == "name"
            and value.children[0].children[0].attrs.get("binding") == view
            and value.children[1].kind == "literal" and type(value.children[1].value) is int
            and value.children[1].value >= 1)


def result_below_parameters(fn, address_taken, *, forwarded=None):
    """Positions of `fn`'s slice parameters whose length bounds every returned value.

    The contract `f(..., s, ...) < s.len` holds when the function returns a
    usize, the parameter is an immutable view whose length cannot change
    during the call, and each return statement returns a value the guards
    above it put below that length. Returns nested anywhere but in if
    branches make the function fail the check, as do readonly parameters."""
    returned = fn.attrs.get("return")
    if returned is None or getattr(returned, "name", None) != "usize":
        return frozenset()
    params = fn.attrs.get("params") or ()
    candidates = {p.attrs["binding"]: position for position, p in enumerate(params)
                  if p.attrs["type"].name == "slice" and not p.attrs.get("mutable")
                  and not p.attrs.get("readonly") and p.attrs["binding"] not in address_taken}
    if not candidates:
        return frozenset()

    def written(node, key):
        return may_write_index(node, key, address_taken)

    def walk(body, proven, view, aliases):
        # Resolve only returned immutable locals. Other calls in the body
        # need no callee lookup or incremental dependency.
        aliases = aliases.copy()
        for statement in body:
            if statement.kind == "return":
                if not statement.children:
                    return False
                value = statement.children[0]
                if _below_length(value, view, proven):
                    return True
                if value.kind == "name":
                    value = aliases.get(value.attrs.get("binding"), value)
                return forwarded is not None and call_index_proven(view, value, forwarded)
            if (forwarded is not None and statement.kind == "bind" and statement.children
                    and statement.children[0].kind == "call" and not statement.attrs.get("mutable")
                    and not statement.attrs.get("borrow_alias") and "binding" in statement.attrs
                    and statement.attrs["binding"] not in address_taken):
                aliases[statement.attrs["binding"]] = statement.children[0]
            stepped = stepped_facts(statement, proven, address_taken)
            asked = _asked_once(statement, written)
            kept = frozenset(fact for fact in proven if not fact_written(fact, statement, asked))
            if statement.kind == "if" and not statement.attrs.get("match_scope"):
                if not walk(statement.attrs.get("body") or (), kept | branch_facts(statement, views, {}, True), view, aliases):
                    return False
                if not walk(statement.attrs.get("else") or (), kept | branch_facts(statement, views, {}, False), view, aliases):
                    return False
            elif _contains_return(statement):
                return False
            proven = facts_after_statement(statement, kept | stepped, views, {}, asked)
            length = length_fact(statement, views)
            if length is not None and length[1] not in address_taken:
                proven |= {length}
        return True

    def ends_in_return(body):
        # Every path must leave through a checked return statement.
        if not body:
            return False
        last = body[-1]
        if last.kind == "return":
            return True
        return (last.kind == "if" and not last.attrs.get("match_scope")
                and ends_in_return(last.attrs.get("body") or ()) and ends_in_return(last.attrs.get("else") or ()))

    if not ends_in_return(fn.children):
        return frozenset()
    views = frozenset(candidates)
    return frozenset(position for view, position in candidates.items()
                     if walk(fn.children, frozenset(), view, {}))


def call_result_facts(statement, views, below_parameters):
    """Facts from `let x = f(..., s, ...)` when f's result is below its parameter's length.

    `below_parameters(call)` gives the parameter positions of the callee
    (see result_below_parameters); the argument there must be a stable
    view of the caller, passed as a plain name."""
    if statement.kind != "bind" or not statement.children or statement.attrs.get("borrow_alias"):
        return frozenset()
    call = statement.children[0]
    resolved = statement.attrs.get("resolved")
    if call.kind != "call" or resolved is None or resolved.name != "usize" or "binding" not in statement.attrs:
        return frozenset()
    arguments = call.children[1:]
    facts = set()
    for position in below_parameters(call):
        if position < len(arguments):
            argument = arguments[position]
            if argument.kind == "name" and argument.attrs.get("binding") in views:
                facts.add((argument.attrs["binding"], statement.attrs["binding"], 0))
    return frozenset(facts)


def callee_result_bounds(call, ir, cache):
    """result_below_parameters of the function `call` names directly, memoised in `cache`.

    A callee that is a local binding (a function value) proves nothing."""
    return _callee_bounds(call, ir, cache, forward=True)


def _callee_bounds(call, ir, cache, *, forward):
    callee = call.children[0] if call.children else None
    if callee is None or callee.kind != "name" or "binding" in callee.attrs or "indirect" in call.attrs:
        return frozenset()
    fn = ir.functions.get(callee.value)
    if fn is None or callee.value in ir.imported:
        return frozenset()
    if callee.value not in cache:
        from crank_lang.semantics.place_addresses import address_taken_bindings
        # Limit forwarding to one extra edge, including in recursive code.
        # Keep leaf answers out of the full cache and read their bodies
        # inside this miss so incremental builds track the dependency.
        leaves = {}

        def leaf(inner):
            return _callee_bounds(inner, ir, leaves, forward=False)

        cache[callee.value] = result_below_parameters(fn, address_taken_bindings(fn, ir),
                                                     forwarded=leaf if forward else None)
    return cache[callee.value]


def call_index_proven(view, index, below_parameters):
    """True when `index` is a call `f(..., view, ...)` whose result is below that argument's length.

    The read runs after the call returned, and `view` is a stable view of
    the caller, so its length is the one the callee saw."""
    if index.kind != "call":
        return False
    arguments = index.children[1:]
    return any(position < len(arguments) and arguments[position].kind == "name"
               and arguments[position].attrs.get("binding") == view
               for position in below_parameters(index))
