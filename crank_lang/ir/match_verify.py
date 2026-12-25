"""Check the evidence behind unchecked variant reads at the match lowering boundary."""
from collections import Counter

from crank_lang.frontend.frontend import BOOL, VOID
from crank_lang.frontend.error_handlers import CAUGHT
from crank_lang.ir.pass_verify import failure, nodes
from crank_lang.semantics.ownership import affine


def _fail(name, node, reason):
    failure("enum match lowering", name, node, reason)


def _condition(name, node, binding):
    """Read the actual ordered disjunction, including grouped unit variants."""
    pending = [node]
    while pending:
        test = pending.pop()
        if test.attrs.get("resolved") != BOOL:
            _fail(name, test, "non-boolean variant test")
        if test.kind == "binary" and test.value == "or" and len(test.children) == 2:
            pending.extend(reversed(test.children))
        elif test.kind == "enum_is":
            _receiver(name, test, binding)
            yield test.attrs.get("tag")
        else:
            _fail(name, test, "expected a variant test")


def _receiver(name, node, binding):
    if (len(node.children) != 1 or node.children[0].kind != "name"
            or node.children[0].value != binding.value
            or node.children[0].attrs.get("resolved") != binding.attrs.get("resolved")
            or type(node.attrs.get("tag")) is not int):
        _fail(name, node, "variant operation lost its scrutinee or integer tag")


def _order(body):
    """Retain statement identity through match and typed handler expansion."""
    order = []
    hidden = {}
    for node in body:
        child = node.children[0] if node.children else None
        if "catch_follow" in node.attrs:
            # There is no payload to read after a handled void call.
            if (node.kind == "expr" and child and child.kind == "enum_take"
                    and child.attrs.get("tag") == "value" and child.attrs.get("resolved") == VOID):
                continue
            if node.kind == "bind" and node.value.startswith(CAUGHT):
                hidden[node.value] = (child.children[0].value, [])
        handler = None
        if node.attrs.get("catch_handler"):
            handler = (node.attrs["catch_handler"], _order(node.attrs["body"]))
        held = child if node.attrs.get("catch_held") else None
        order.append((node.children[0] if node.kind == "match" else node, handler, held))
    if hidden:
        for use in nodes(body):
            if use.kind == "name" and use.value in hidden:
                hidden[use.value][1].append(use)
    return order, hidden


def _selector(value):
    """Only a hidden nested payload can acquire a move during lowering."""
    if value.kind == "prefix" and value.value == "move" and len(value.children) == 1:
        source = value.children[0]
        if source.kind == "name" and source.value.startswith("@nested_"):
            return source
    return value


def _check_order(name, binding, body, plan, rest):
    order, hidden = plan
    if rest and not order and len(body) == 1:
        empty = body[0]
        if (empty.kind == "if" and len(empty.children) == 1 and empty.children[0].kind == "literal"
                and empty.children[0].value is True and not empty.attrs.get("body") and not empty.attrs.get("else")):
            return
    position = 0
    if hidden:
        live = {id(item) for item in nodes(body)}
    for original, handler, held in order:
        node = body[position] if position < len(body) else None
        if original.kind == "bind" and original.value in hidden and node is not original:
            # A hidden error binding can disappear only when each use has
            # become a direct error read from the same held result.
            source, uses = hidden[original.value]
            for use in uses:
                if (id(use) not in live or use.kind != "enum_take" or use.attrs.get("tag") != "error"
                        or len(use.children) != 1 or use.children[0].kind != "name"
                        or use.children[0].value != source):
                    _fail(name, use, "catch fallback lost its error binding")
            continue
        block = node and node.attrs.get("body")
        selector = (_selector(block[0].children[0]) if block and block[0].attrs.get("match_scrutinee")
                    and block[0].children else node)
        if selector is not original:
            _fail(name, binding, "changed arm statements or exit order")
        if held is not None and (len(node.children) != 1 or node.children[0] is not held):
            _fail(name, node, "changed held catch expression")
        if handler is not None:
            source, statements = handler
            if node.kind != "if" or node.attrs.get("else") or len(node.children) != 1:
                _fail(name, node, "invalid catch handler")
            test = node.children[0]
            if (test.kind != "enum_is" or test.attrs.get("tag") != "error" or len(test.children) != 1
                    or test.children[0].kind != "name" or test.children[0].value != source):
                _fail(name, node, "catch handler tests a different result")
            _check_order(name, binding, block or (), statements, False)
        position += 1
    if position != len(body):
        _fail(name, binding, "changed arm statements or exit order")


def _parts(arm):
    """For each variant of a checked arm that binds names: (tag, payload type, name -> (field or None, type), ignored fields)."""
    parts = []
    for part in (arm, *arm.attrs.get("alternatives", ())):
        fields = part.attrs.get("bindings")
        names = ({part.attrs["payload_name"]: (None, part.attrs["type"])} if fields is None else
                 {f.value: (f.attrs["field"], f.attrs["type"]) for f in fields if f.value != "_"})
        names.pop("_", None)
        names.pop(None, None)
        parts.append((part.attrs["tag"], part.attrs["type"], names,
                      tuple((f.attrs["field"], f.attrs["type"], f.token) for f in reversed(fields or ()) if f.value == "_")))
    return parts


def _shared_prefix(name, binding, arm, parts, borrowed, known, records):
    """Check what an arm of several variants reads: one place for each variant and name, one body behind them.

    Returns the accesses and the number of statements."""
    names = list(parts[0][2])
    if any(list(sorted(part[2])) != sorted(names) or any(part[2][key][1] != parts[0][2][key][1] for key in names) for part in parts):
        _fail(name, binding, "the variants of an arm bind different names or types")
    accesses = []

    def access(node, kind, ty):
        _receiver(name, node, binding)
        # The first read of the arm checks the tag for the others.
        if node.kind != kind or node.attrs.get("resolved") != ty or node.attrs.get("tag_known") != ("tested" if accesses else known):
            _fail(name, node, "payload access diverged from checked arm")
        accesses.append(node)

    if arm and arm[0].kind == "destructure":
        head = arm[0]
        take = head.children[0]
        first = next((part for part in parts if part[0] == take.attrs.get("tag")), None)
        if borrowed or first is None or [b.value for b in head.attrs["bindings"]] != names:
            _fail(name, head, "wrong payload destructure")
        access(take, "enum_take", first[1])
        wanted = tuple((tag, payload, tuple(held[key][0] for key in names),
                        tuple(field for field in ignored if affine(field[1], records))) for tag, payload, held, ignored in parts)
        if (take.attrs.get("layouts") != wanted
                or any((b.attrs.get("field"), b.attrs.get("type")) != first[2][b.value] for b in head.attrs["bindings"])):
            _fail(name, head, "a variant gives up other fields than its pattern names")
        return accesses, 1
    if not borrowed and any(affine(payload, records) for _, payload, _, _ in parts):
        _fail(name, binding, "an owned payload is read without taking it")
    if len(arm) < len(names):
        _fail(name, binding, "missing payload field")
    for item, key in zip(arm, names):
        ty = parts[0][2][key][1]
        if (item.kind != "bind" or item.value != key or item.attrs.get("mutable") or item.attrs.get("resolved") != ty
                or len(item.children) != 1 or item.attrs.get("borrow_alias") and not borrowed):
            _fail(name, item, "wrong field binding")
        access(item.children[0], "enum_borrow", ty)
        if item.children[0].attrs.get("layouts") != tuple((tag, held[key][0]) for tag, _, held, _ in parts):
            _fail(name, item, "a variant reads another field than its pattern names")
    return accesses, len(names)


def _payload_prefix(name, binding, arm, fields, local):
    head = arm[0]
    if not fields:
        if head.kind != "bind" or head.value != local or head.attrs.get("mutable"):
            _fail(name, head, "wrong payload binding")
        return 1
    if head.kind == "destructure":
        pattern = head.attrs.get("pattern", {})
        if any(key not in pattern or pattern[key].value != value or pattern[key].attrs.get("type") != ty
               for key, value, ty in fields):
            _fail(name, head, "wrong payload destructure")
        return 1
    if len(arm) <= len(fields):
        _fail(name, binding, "missing payload field")
    for item, (key, value, ty) in zip(arm[1:], fields):
        if (item.kind != "bind" or item.value != value or item.attrs.get("resolved") != ty
                or len(item.children) != 1 or item.attrs.get("mutable")):
            _fail(name, item, "wrong field binding")
        member = item.children[0]
        if (member.kind != "member" or member.value != key or member.attrs.get("resolved") != ty
                or len(member.children) != 1 or member.children[0].kind != "name"
                or member.children[0].value != head.value):
            _fail(name, member, "wrong payload field")
    return len(fields) + 1


class MatchEvidence:
    def __init__(self, ir):
        self.plans = {}
        for name, fn in ir.functions.items():
            for match in nodes(fn.children):
                if match.kind != "match":
                    continue
                arms = []
                for arm in match.attrs["arms"]:
                    tags = tuple(arm.attrs.get("tags") or (arm.attrs["tag"],))
                    reads = (any(field.value != "_" for field in arm.attrs["bindings"])
                             if "bindings" in arm.attrs else arm.attrs["payload_name"] not in (None, "_"))
                    fields = tuple((f.attrs["field"], f.value, f.attrs["type"])
                                   for f in arm.attrs.get("bindings", ()) if f.value != "_")
                    # Whole payloads of one type start at one place, so they are one read as for a single variant.
                    parts = _parts(arm) if reads and len(tags) > 1 else None
                    if parts and all(held.get(arm.attrs["payload_name"], ("",))[0] is None for _, _, held, _ in parts):
                        if any(part[1] != arm.attrs["type"] for part in parts): _fail(name, arm, "payloads of one arm differ")
                        parts = None
                    arms.append((tags, parts or arm.attrs["type"] if reads else None, fields,
                                 arm.attrs["payload_name"], _order(arm.children)))
                source = match.children[0]
                self.plans[name, id(source)] = (match, source.attrs["resolved"],
                    bool(match.attrs.get("borrowed")), bool(match.attrs.get("wildcard")), arms,
                    _order(match.attrs.get("else", ())))

    def verify(self, ir):
        for name, fn in ir.functions.items():
            expected = Counter()
            actual = Counter()
            for node in nodes(fn.children):
                if node.kind == "match":
                    _fail(name, node, "unlowered match")
                if node.kind in ("enum_take", "enum_borrow") and (
                        "tag_known" in node.attrs or type(node.attrs.get("tag")) is int):
                    actual[id(node)] += 1
                body = node.attrs.get("body")
                if not body or not body[0].attrs.get("match_scrutinee"):
                    continue
                binding = body[0]
                if (node.kind != "if" or not node.attrs.get("match_scope") or node.attrs.get("else")
                        or len(node.children) != 1 or node.children[0].kind != "literal"
                        or node.children[0].value is not True or binding.kind != "bind"
                        or len(binding.children) != 1 or binding.attrs.get("mutable")):
                    _fail(name, node, "invalid scrutinee scope")
                value = binding.children[0]
                source = _selector(value)
                plan = self.plans.pop((name, id(source)), None)
                if plan is None:
                    _fail(name, binding, "unexpected or repeated scrutinee")
                match, ty, borrowed, wildcard, arms, fallback = plan
                transfer = bool(match.attrs.get("pattern_path")) and not borrowed and affine(ty, ir.records)
                if (value is not source) != transfer or value.attrs.get("resolved") != ty:
                    _fail(name, binding, "incorrect nested payload transfer")
                if binding.attrs.get("resolved") != ty or bool(binding.attrs.get("borrow_alias")) != borrowed:
                    _fail(name, binding, "scrutinee type or borrow mode changed")
                chain = body[1:]
                for index, (tags, payload, fields, local, order) in enumerate(arms):
                    tested = wildcard or index < len(arms) - 1
                    if tested:
                        if len(chain) != 1 or chain[0].kind != "if" or len(chain[0].children) != 1:
                            _fail(name, binding, "missing variant branch")
                        branch = chain[0]
                        if tuple(_condition(name, branch.children[0], binding)) != tags:
                            _fail(name, branch, "variant tests diverged from checked arms")
                        arm, chain = branch.attrs.get("body", ()), branch.attrs.get("else", ())
                    else:
                        arm = chain
                    if payload is None:
                        _check_order(name, binding, arm, order, not tested)
                        continue
                    if type(payload) is list:
                        accesses, prefix = _shared_prefix(name, binding, arm, payload, borrowed, "tested" if tested else "rest", ir.records)
                        expected.update(map(id, accesses))
                        _check_order(name, binding, arm[prefix:], order, not tested)
                        continue
                    if not arm or arm[0].kind not in ("bind", "destructure") or len(arm[0].children) != 1:
                        _fail(name, binding, "missing arm payload binding")
                    access = arm[0].children[0]
                    _receiver(name, access, binding)
                    if (access.kind != ("enum_borrow" if borrowed else "enum_take")
                            or access.attrs.get("tag") != tags[0] or access.attrs.get("tags", tags[:1]) != tags or access.attrs.get("resolved") != payload
                            or access.attrs.get("tag_known") != ("tested" if tested else "rest")):
                        _fail(name, access, "payload access diverged from checked arm")
                    expected[id(access)] += 1
                    prefix = _payload_prefix(name, binding, arm, fields, local)
                    _check_order(name, binding, arm[prefix:], order, not tested)
                if wildcard:
                    _check_order(name, binding, chain, fallback, True)
            if actual != expected:
                _fail(name, fn, "unexpected variant payload access outside its checked arm")
        for (name, _), (match, *_) in self.plans.items():
            _fail(name, match, "missing scrutinee")
