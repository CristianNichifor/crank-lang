"""Check the evidence behind unchecked variant reads at the match lowering boundary."""
from collections import Counter

from crank_lang.frontend.frontend import BOOL
from crank_lang.ir.pass_verify import failure, nodes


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
                    arms.append((tags, arm.attrs["type"] if reads else None))
                source = match.children[0]
                self.plans[name, id(source)] = (match, source.attrs["resolved"],
                    bool(match.attrs.get("borrowed")), bool(match.attrs.get("wildcard")), arms)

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
                plan = self.plans.pop((name, id(binding.children[0])), None)
                if plan is None:
                    _fail(name, binding, "unexpected or repeated scrutinee")
                _, ty, borrowed, wildcard, arms = plan
                if binding.attrs.get("resolved") != ty or bool(binding.attrs.get("borrow_alias")) != borrowed:
                    _fail(name, binding, "scrutinee type or borrow mode changed")
                chain = body[1:]
                for index, (tags, payload) in enumerate(arms):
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
            if actual != expected:
                _fail(name, fn, "unexpected variant payload access outside its checked arm")
        for (name, _), (match, *_) in self.plans.items():
            _fail(name, match, "missing scrutinee")
