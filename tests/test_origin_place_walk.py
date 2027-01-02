"""One leading field path per projection chain. Index operands have their own."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault, Ty
from crank_lang.semantics.origins import Origins
from tools.checks.conformance import checked


def place(kind, *children, value=None, **attrs):
    return SimpleNamespace(kind=kind, children=children, value=value,
                           attrs={"resolved": Ty("usize"), **attrs})


def original_path(node):
    chain = []
    while node.kind in {"member", "index", "slice", "enum_borrow", "deref"} or (
            node.kind == "prefix" and node.value == "mut"):
        if node.kind != "prefix":
            chain.append(node)
        node = node.children[0]
    if node.kind != "name" or node.attrs.get("binding") is None:
        return None
    fields = []
    for item in reversed(chain):
        if item.kind != "member":
            break
        fields.append(item.value)
    return node, node.attrs["binding"], tuple(fields)


class PlaceWalkTests(unittest.TestCase):
    def setUp(self):
        analysis = self.analysis = Origins.__new__(Origins)
        analysis.ir = SimpleNamespace(records={})
        analysis.scalar_names = frozenset({"usize"})
        analysis.task_loans = ()
        analysis.redirects, analysis.views = {}, {}
        analysis.place_nodes, analysis.access_paths = {}, {}
        analysis.enforce = analysis.ir_drops = False

    def test_nested_index_reads_each_base_once(self):
        root, offset = place("name", binding=1), place("name", binding=2)
        left = place("member", root, value="rows")
        for _ in range(32):
            left = place("member", left, value="next")
        right = place("member", place("member", offset, value="node"), value="index")
        expr = place("member", place("index", left, right), value="item")
        with patch.object(self.analysis, "access_path", wraps=self.analysis.access_path) as paths:
            self.assertEqual(self.analysis.expression(expr), {1})
        self.assertEqual(self.analysis.access_paths,
                         {id(root): original_path(expr)[1:], id(offset): original_path(right)[1:]})
        self.assertIs(self.analysis.place_nodes[id(root)], expr)
        self.assertIs(self.analysis.place_nodes[id(offset)], right)
        self.assertEqual(paths.call_count, 2)

    def test_leading_fields_stop_at_first_projection(self):
        for kind in ("index", "slice", "enum_borrow", "deref", "member", "prefix"):
            at = place("member", place("name", binding=1), value="rows")
            at = place(kind, at, value="mut" if kind == "prefix" else "child")
            for projection in ("member", "index", "member", "slice", "member"):
                at = place(projection, at, value="item")
                self.assertEqual(self.analysis.access_path(at), original_path(at))
        for base in (place("call"), place("name"), place("prefix", place("name", binding=7), value="move")):
            self.assertIsNone(self.analysis.access_path(place("member", base, value="field")))

    def test_compare_fresh_ir_and_diagnostics_with_repeated_walk(self):
        expression = Origins.expression

        def repeated(analysis, node, borrowed=frozenset(), exclusive=frozenset(), path_known=False):
            return expression(analysis, node, borrowed, exclusive)

        def outcome(path):
            try:
                return checked(path).dump()
            except Fault as fault:
                d = fault.diagnostic
                return d.code, d.message, d.token, d.hint, d.notes

        for fixture in ("pass/reference-fields-beside-mut.crk", "reject/field-borrow-call-push-same-buffer.crk"):
            path = Path(__file__).parent / fixture
            with self.subTest(fixture=fixture):
                with (patch.object(Origins, "expression", repeated),
                      patch.object(Origins, "access_path", staticmethod(original_path))):
                    expected = outcome(path)
                if fixture.startswith("reject"):
                    self.assertEqual(expected[0], "E172")
                else:
                    self.assertIsInstance(expected, dict)
                self.assertEqual(outcome(path), expected)
