"""Thawing a lowered-body image rebuilds the same graph as the plain record decoder."""
import marshal
from pathlib import Path
import unittest

from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir import immutable_ir
from crank_lang.ir.immutable_ir import _ImageBuilder, _encode_image, _thaw_lowered_body
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]
PROGRAMS = ("tests/pass/traits-derived-order.crk", "tests/pass/generic-casts.crk")


def reference_thaw(image, validate=None):
    """One decode call per edge, atoms included: the definition of the format."""
    (root,), records = marshal.loads(image)
    memo, valid = {}, [True]

    def decode(edge):
        if type(edge) is not tuple:
            return edge
        index = edge[0]
        if index in memo:
            return memo[index]
        record = records[index]
        kind = immutable_ir._GRAPH_CLASSES[record[0]]
        if kind in immutable_ir._MUTABLE_CLASSES:
            value = object.__new__(immutable_ir._MUTABLE_CLASSES[kind])
            object.__setattr__(value, "__dict__", decode(record[1]))
            if validate is not None and valid[0] and kind is immutable_ir.FrozenNode:
                valid[0] = validate(value)
        elif kind is immutable_ir.FrozenOrderedMapping:
            value = {decode(k): decode(v) for k, v in record[1]}
        else:
            value = immutable_ir._CONTAINERS[record[1]](decode(item) for item in record[2])
        memo[index] = value
        return value

    body = decode(root)
    return body if valid[0] else None


def shape(value):
    """Types, order, atoms and aliasing of a graph, as the encoder numbers them."""
    return _encode_image((value,))


class ThawLoweredBodyTests(unittest.TestCase):
    def assert_same(self, image):
        expected, actual = reference_thaw(image), _thaw_lowered_body(image)
        self.assertEqual(shape(actual), shape(expected))
        self.assertEqual(_ImageBuilder.capture(actual), image)
        return actual

    def test_real_lowered_functions_thaw_identically(self):
        thawed = 0
        for program in PROGRAMS:
            path = ROOT / program
            _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
            self.assertEqual(diagnostics, [])
            ir = lower(checker, stable_bindings=True)
            for name, function in ir.functions.items():
                with self.subTest(program=program, function=name):
                    image = _ImageBuilder.capture(function)
                    body = self.assert_same(image)
                    self.assertIsNot(body, function)
                    self.assertEqual(body.value, name)
                    thawed += 1
        self.assertGreater(thawed, 3)

    def test_aliases_containers_and_falsy_values_are_preserved(self):
        token = Token("name", "x", 3, 4, 2, 7, "a.crk")
        shared = {"resolved": Ty("i32"), "empty": {}, "none": None, "zero": 0, "no": False}
        leaf = Node("name", token, "x", attrs=shared)
        other = Node("name", token, "", attrs=shared)
        root = Node("call", token, None, children=[leaf, other, leaf], attrs={
            "pair": (leaf, 1, "text", b"bytes", 2.5), "names": {"b", "a"}, "frozen": frozenset({1, 2}),
            "nested": [[], (), [None, [leaf]]], 7: "integer key", ("tuple", "key"): other})
        body = self.assert_same(_ImageBuilder.capture(root))
        self.assertIs(body.children[0], body.children[2])
        self.assertIs(body.children[0].attrs, body.children[1].attrs)
        self.assertIs(body.children[0].token, body.token)
        self.assertIs(body.attrs["pair"][0], body.children[0])
        self.assertIs(type(body.attrs["pair"]), tuple)
        self.assertIs(type(body.attrs["names"]), set)
        self.assertIs(type(body.attrs["frozen"]), frozenset)
        self.assertEqual(body.attrs["nested"], [[], (), [None, [body.children[0]]]])
        self.assertIs(body.children[0].attrs["empty"], body.children[1].attrs["empty"])
        self.assertIsNot(_thaw_lowered_body(_ImageBuilder.capture(root)).attrs, body.attrs)

    def test_atom_roots_are_returned_unchanged(self):
        for atom in (None, 0, "", "text", False, 2.5, b""):
            with self.subTest(atom=atom):
                image = _ImageBuilder.capture(atom)
                self.assertEqual(_thaw_lowered_body(image), reference_thaw(image))
                self.assertIs(type(_thaw_lowered_body(image)), type(atom))

    def test_validation_sees_the_same_nodes_in_the_same_order(self):
        token = Token("name", "x", 0, 1, 1, 1)
        leaves = [Node("name", token, f"n{i}") for i in range(4)]
        root = Node("block", token, "root", children=[
            Node("call", token, "inner", children=leaves[:2], attrs={"body": [leaves[2]]}), leaves[3], leaves[0]])
        image = _ImageBuilder.capture(root)
        for reject in (None, "n1", "inner", "root"):
            with self.subTest(reject=reject):
                seen = [], []

                def validator(log):
                    def validate(node):
                        log.append((node.kind, node.value, len(node.children)))
                        return node.value != reject
                    return validate

                expected = reference_thaw(image, validator(seen[0]))
                actual = _thaw_lowered_body(image, _validate_node=validator(seen[1]))
                self.assertEqual(seen[1], seen[0])
                self.assertEqual(actual is None, expected is None)
                self.assertEqual(actual is None, reject is not None)


if __name__ == "__main__":
    unittest.main()
