"""Name resolution and the list of indexes equal their plain restatements.

`Bindings.expression` walks one worklist where it used to call itself for each
operand, and `_collect` finds an index with an operand that is not plain without
copying the operands. Random expressions compare both with the direct forms.
"""
import random
import unittest
from types import SimpleNamespace

from crank_lang.frontend.frontend import Node, Ty, expression_children
from crank_lang.semantics.liveness import _PLAIN, Bindings, uses

INT = Ty("i32")
ENV = {"a": 1, "b": 2, "c": 3, "context": 9}


class Expressions:
    """Random operands: calls with and without a type operand, records, indexes, shared parts."""

    def __init__(self, seed):
        self.random = random.Random(seed)
        self.made = []

    def node(self, kind, value=None, children=(), **attrs):
        made = Node(kind, None, value, list(children), attrs)
        self.made.append(made)
        return made

    def expression(self, depth=4):
        choice = self.random.random()
        if depth == 0 or choice < .3:
            name = self.random.choice(["a", "b", "c", "context", "unknown"])
            # A name may hold a binding of an earlier pass.
            stale = {"binding": 70} if self.random.random() < .2 else {}
            return self.node("name", name, **stale)
        if choice < .38:
            return self.node("literal", "1")
        if choice < .43 and self.made:
            return self.random.choice(self.made)  # reachable twice
        if choice < .6:
            callee = self.random.choice(["f", "size_of", "native_allocator"])
            fields = {"fields": {k: self.expression(depth - 1) for k in "xy"}} if self.random.random() < .2 else {}
            return self.node("call", None, [self.node("name", callee),
                                            *(self.expression(depth - 1) for _ in range(self.random.randrange(4)))], **fields)
        if choice < .7:
            keys = self.random.choice(["", "x", "xy"])
            return self.node("record", "R", [self.expression(depth - 1) for _ in range(self.random.randrange(2))],
                             fields={k: self.expression(depth - 1) for k in keys})
        if choice < .85:
            kind, count = self.random.choice([("index", 1), ("index", 2), ("slice", 3), ("slice", 2)])
            return self.node(kind, None, [self.expression(depth - 1) for _ in range(count)])
        return self.node("binary", "+", [self.expression(depth - 1), self.expression(depth - 1)])


def plain_expression(env, node):
    """The resolution as it was written: one call per operand."""
    if node.kind == "name" and node.value != "context" and node.value in env:
        node.attrs["binding"] = env[node.value]
    for child in expression_children(node):
        plain_expression(env, child)


def plain_indexes(statement):
    found = []
    pending = [*statement.children]
    for item in pending:
        if item.kind == "call" or "fields" in item.attrs:
            pending.extend(expression_children(item))
        elif item.children:
            pending.extend(item.children)
            if item.kind in {"index", "slice"} and not all([part.kind in _PLAIN for part in item.children[1:]]):
                found.append(item)
    return found


def resolved(nodes):
    """The binding of every node that was made, in the order of its making."""
    return [(node.kind, node.value, node.attrs.get("binding")) for node in nodes]


def bindings(collected=None):
    made = Bindings(SimpleNamespace(functions={}, moving_views=set()))
    made.env = dict(ENV)
    made.collected = collected
    return made


class ExpressionResolution(unittest.TestCase):
    def test_worklist_resolves_the_names_of_the_recursive_form(self):
        for seed in range(300):
            mine, plain = Expressions(seed), Expressions(seed)
            root, same = mine.expression(), plain.expression()
            bindings().expression(root)
            plain_expression(ENV, same)
            self.assertEqual(resolved(mine.made), resolved(plain.made), seed)

    def test_context_and_unknown_names_keep_what_they_held(self):
        made = Expressions(0)
        context, unknown, stale = made.node("name", "context"), made.node("name", "unknown", binding=70), made.node("name", "a", binding=70)
        bindings().expression(made.node("binary", "+", [context, made.node("binary", "+", [unknown, stale])]))
        self.assertNotIn("binding", context.attrs)
        self.assertEqual(unknown.attrs["binding"], 70)
        self.assertEqual(stale.attrs["binding"], 1)

    def test_depth_of_an_expression_is_not_bounded_by_the_stack(self):
        leaf = Node("name", None, "b")
        root = leaf
        for _ in range(5000):
            root = Node("unary", None, "-", [root])
        bindings().expression(root)
        self.assertEqual(leaf.attrs["binding"], 2)
        while root.children:  # taken apart link by link
            root = root.children.pop()

    def test_both_block_passes_resolve_alike(self):
        def function(seed):
            made = Expressions(seed)
            body = []
            for _ in range(made.random.randrange(1, 8)):
                if made.random.random() < .5:
                    body.append(made.node("bind", made.random.choice("abc"), [made.expression(3)], resolved=INT))
                else:
                    body.append(made.node("expr", None, [made.expression(3)]))
            return made, Node("function", None, "main", body, {"params": []})

        for seed in range(200):
            (mine, first), (other, second) = function(seed), function(seed)
            direct = Bindings(SimpleNamespace(functions={"main": first}, moving_views=set()))
            direct.run()
            recording = Bindings(SimpleNamespace(functions={"main": second}, moving_views=set()))
            recording.collected = {}
            recording.run()
            self.assertEqual(resolved(mine.made), resolved(other.made), seed)
            self.assertEqual(direct.info.keys(), recording.info.keys(), seed)


class CollectedIndexes(unittest.TestCase):
    def test_indexes_are_those_of_the_plain_test_in_its_order(self):
        seen = 0
        for seed in range(300):
            made = Expressions(seed)
            statement = made.node("expr", None, [made.expression(), made.expression()])
            pass_ = bindings({})
            pass_._collect(statement)
            expected = plain_indexes(statement)
            seen += len(expected)
            self.assertEqual([id(node) for node in pass_.indexes], [id(node) for node in expected], seed)
            if not pass_.rebound:
                self.assertEqual(pass_.collected[id(statement)][1], uses(statement), seed)
        self.assertGreater(seen, 50)

    def test_an_index_is_listed_once_at_its_first_operand_that_is_not_plain(self):
        def name(value):
            return Node("name", None, value)

        def call():
            return Node("call", None, None, [name("f"), name("a")])

        plain = Node("index", None, None, [call(), name("a")])  # the base may be a call
        literal = Node("slice", None, None, [name("a"), Node("literal", None, "0"), name("b")])
        single = Node("index", None, None, [call()])
        late = Node("slice", None, None, [name("a"), name("b"), call()])
        both = Node("slice", None, None, [name("a"), call(), call()])
        pass_ = bindings({})
        pass_._collect(Node("expr", None, None, [plain, literal, single, late, both]))
        self.assertEqual([id(node) for node in pass_.indexes], [id(late), id(both)])


if __name__ == "__main__":
    unittest.main()
