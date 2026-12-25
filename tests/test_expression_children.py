"""expression_children: same operands, order, duplicates and list identity as the plain definition."""
import unittest

from crank_lang.frontend.frontend import Node, TYPE_OPERAND_POSITIONS, Token, compile_source, expression_children
from crank_lang.ir.ir import lower

PROGRAM = """import "base:mem"

error Error { include mem.ArenaError, include mem.Error }

type Point { x: i32, y: i32 }
type Pair { first: Point, second: Point }

fn squares(space: mut Arena, n: u32) -> Error!Buffer(u32) {
    mut out = try buffer.reserve(u32, mut space, n as usize)
    for i in 0..n { try buffer.push(mut out, i * i) }
    return move out
}

fn sum(items: []u32) -> u32 {
    mut total: u32 = 0
    for item in items { total += item }
    return total
}

fn main() -> Error!void {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    let values = try squares(mut space, 4)
    let pair = Pair { first: Point { x: 1, y: 2 }, second: Point { x: 3, y: 4 } }
    let small = (sum(values) as u64) as u8
    print(sum(values), pair.first.x + pair.second.y, small)
}
"""


def plain(node):
    """The definition the function must agree with, written without shortcuts."""
    children = node.children
    if node.kind == "call":
        type_index = 0 if children[0].value == "native_allocator" else TYPE_OPERAND_POSITIONS.get(children[0].value)
        children = children[1:]
        if type_index is not None:
            children = children[:type_index] + children[type_index + 1:]
    fields = node.attrs.get("fields")
    return [*children, *fields.values()] if fields else children


TOKEN = Token("id", "x", 0, 1, 1, 1, "a296.crk")


def leaf(value):
    return Node("name", TOKEN, value)


def call(callee, count):
    return Node("call", TOKEN, None, [leaf(callee), *(leaf(f"a{i}") for i in range(count))])


def nodes(root):
    pending, seen = [root], set()
    while pending:
        node = pending.pop()
        if type(node) is not Node or id(node) in seen: continue
        seen.add(id(node))
        yield node
        pending.extend(node.children)
        for value in node.attrs.values():
            if type(value) is list: pending.extend(value)
            elif type(value) is dict: pending.extend(value.values())
            else: pending.append(value)


def identities(items):
    return [id(item) for item in items]


class ExpressionChildrenTest(unittest.TestCase):
    def same(self, node):
        children, attrs, state = list(node.children), dict(node.attrs), dict(vars(node))
        expected, found = plain(node), expression_children(node)
        self.assertIs(type(found), list)
        self.assertEqual(identities(found), identities(expected), node.kind)
        self.assertEqual(found is node.children, expected is node.children, node.kind)
        # The node is left as it was: no operand removed and nothing remembered on it.
        self.assertEqual(identities(node.children), identities(children))
        self.assertEqual(node.attrs, attrs)
        self.assertEqual(list(node.attrs), list(attrs))
        self.assertEqual(vars(node).keys(), state.keys())
        for name, value in state.items():
            self.assertIs(getattr(node, name), value)
        return found

    def test_a_plain_node_returns_its_own_list(self):
        first, second = leaf("a"), leaf("b")
        for attrs in ({}, {"fields": {}}, {"fields": None}, {"type": "i32"}):
            node = Node("binary", TOKEN, "+", [first, second], dict(attrs))
            found = self.same(node)
            self.assertIs(found, node.children)
            self.assertEqual(identities(found), identities([first, second]))
        empty = Node("int", TOKEN, 1)
        self.assertIs(self.same(empty), empty.children)

    def test_a_call_returns_a_fresh_list_without_callee_and_type_operand(self):
        names = [*TYPE_OPERAND_POSITIONS, "native_allocator", "print", None, 7, ("a", 1)]
        for name in names:
            for count in range(5):
                node = call(name, count)
                found = self.same(node)
                self.assertIsNot(found, node.children)
                position = 0 if name == "native_allocator" else TYPE_OPERAND_POSITIONS.get(name) if isinstance(name, str) else None
                operands = node.children[1:]
                if position is not None and position < len(operands):
                    self.assertEqual(len(found), count - 1, (name, count))
                    self.assertNotIn(id(operands[position]), identities(found))
                else:
                    self.assertEqual(identities(found), identities(operands), (name, count))
                # Changing the result never changes the call.
                found.append(leaf("extra"))
                self.assertEqual(len(node.children), count + 1)
                self.assertEqual(len(expression_children(node)), len(found) - 1)

    def test_every_type_operand_position_is_a_plain_index(self):
        for name, position in TYPE_OPERAND_POSITIONS.items():
            self.assertIs(type(position), int, name)
            self.assertGreaterEqual(position, 0, name)

    def test_duplicates_and_order_are_kept(self):
        shared, other = leaf("shared"), leaf("other")
        plain_node = Node("array", TOKEN, None, [shared, other, shared])
        self.assertEqual(identities(self.same(plain_node)), identities([shared, other, shared]))
        typed = Node("call", TOKEN, None, [leaf("arena_reserve"), shared, leaf("T"), shared, other, shared])
        self.assertEqual(identities(self.same(typed)), identities([shared, shared, other, shared]))
        untyped = Node("call", TOKEN, None, [shared, shared, other, shared])
        self.assertEqual(identities(self.same(untyped)), identities([shared, other, shared]))
        record = Node("record", TOKEN, "R", [other], {"fields": {"b": shared, "a": other, "c": shared}})
        self.assertEqual(identities(self.same(record)), identities([other, shared, other, shared]))

    def test_fields_follow_the_children_in_a_fresh_list(self):
        x, y, base = leaf("x"), leaf("y"), leaf("base")
        fields = {"y": y, "x": x}
        record = Node("record", TOKEN, "Point", [base], {"fields": fields, "type": "Point"})
        found = self.same(record)
        self.assertIsNot(found, record.children)
        self.assertEqual(identities(found), identities([base, y, x]))
        self.assertIs(record.attrs["fields"], fields)
        self.assertEqual(list(fields), ["y", "x"])
        with_call = Node("call", TOKEN, None, [leaf("buffer.reserve"), leaf("T"), base], {"fields": fields})
        self.assertEqual(identities(self.same(with_call)), identities([base, y, x]))

    def test_a_malformed_call_fails_as_before(self):
        for node, error in ((Node("call", TOKEN), IndexError), (Node("call", TOKEN, None, [leaf([])]), TypeError),
                            (Node("call", TOKEN, None, [object()]), AttributeError)):
            with self.assertRaises(error): plain(node)
            with self.assertRaises(error): expression_children(node)

    def test_results_are_not_shared_between_calls(self):
        node = call("buffer.reserve", 3)
        first, second = expression_children(node), expression_children(node)
        self.assertIsNot(first, second)
        self.assertEqual(identities(first), identities(second))
        record = Node("record", TOKEN, "R", [], {"fields": {"a": leaf("a")}})
        self.assertIsNot(expression_children(record), expression_children(record))

    def test_checked_and_lowered_programs_agree_with_the_plain_definition(self):
        _, _, checker, diagnostics = compile_source(PROGRAM)
        self.assertEqual(diagnostics, [], [d.message for d in diagnostics])
        seen = {"call": 0, "typed": 0, "fields": 0, "plain": 0}
        for functions in (checker.functions, lower(checker).functions):
            for function in functions.values():
                for node in nodes(function):
                    if node.kind == "call" and (not node.children or type(node.children[0]) is not Node): continue
                    found = self.same(node)
                    if node.kind == "call":
                        seen["typed" if len(found) < len(node.children) - 1 else "call"] += 1
                    else:
                        seen["fields" if found is not node.children else "plain"] += 1
        for shape, count in seen.items():
            self.assertGreater(count, 0, shape)


if __name__ == "__main__":
    unittest.main()
