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
                    arms.append((tags, arm.attrs["type"] if reads else None, fields,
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
                    if not arm or arm[0].kind not in ("bind", "destructure") or len(arm[0].children) != 1:
                        _fail(name, binding, "missing arm payload binding")
                    access = arm[0].children[0]
                    _receiver(name, access, binding)
                    if (access.kind != ("enum_borrow" if borrowed else "enum_take")
                            or access.attrs.get("tag") != tags[0] or access.attrs.get("resolved") != payload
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
