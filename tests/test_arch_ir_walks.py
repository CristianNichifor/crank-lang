"""The lowering walks of crank_lang/ir/ir.py skip lookups and calls, never nodes."""
import unittest

from crank_lang.frontend.frontend import Fault, Node, Token, Ty
from crank_lang.ir import ir as ir_module
from crank_lang.ir.ir import Lowerer, _validate_literals

TOKEN = Token("name", "x", 0, 1, 1, 1, "walks.crk")


def lowerer():
    made = Lowerer.__new__(Lowerer)
    made._erase_raw_pointers = True
    made._has_drop_impls = False
    made._function_reuse = None
    made._active_source_function = None
    made.token = TOKEN
    return made


def reference_subst(self, value, mapping):
    """The recursive definition: one call per member of every list and dict."""
    if isinstance(value, Ty): return Lowerer.subst(self, value, mapping)
    if isinstance(value, list): return [reference_subst(self, v, mapping) for v in value]
    if isinstance(value, dict): return {k: reference_subst(self, v, mapping) for k, v in value.items()}
    return value


def literal(value, ty, line):
    return Node("literal", Token("int", str(value), 0, 1, line, 1, "walks.crk"), value, attrs={"resolved": Ty(ty)})


class SubstitutionTest(unittest.TestCase):
    def test_containers_match_the_recursive_definition(self):
        made, mapping = lowerer(), {"T": Ty("i32")}
        leaf = Node("name", TOKEN, "leaf")
        inner = [Ty("T"), leaf, "text", 3, 2.5, True, None, (Ty("T"),)]
        attrs = {"resolved": Ty("T"), "body": [leaf], "fields": {"a": leaf, "b": Ty("slice", Ty("T"))},
                 "nested": inner, "flag": False, "count": 7, "name": "T", "none": None}
        got, expected = made.subst(attrs, mapping), reference_subst(made, attrs, mapping)
        self.assertEqual(got, expected)
        self.assertEqual(list(got), list(attrs))
        self.assertEqual(got["resolved"], Ty("i32"))
        self.assertEqual(got["fields"]["b"], Ty("slice", Ty("i32")))
        self.assertEqual(got["name"], "T")  # a string is never a type parameter
        self.assertEqual(got["nested"][7], (Ty("T"),))  # tuples are kept, as before
        # Fresh containers, the same member nodes.
        for key in ("body", "fields", "nested"):
            self.assertIsNot(got[key], attrs[key])
        self.assertIsNot(got, attrs)
        self.assertIs(got["body"][0], leaf)
        self.assertIs(got["fields"]["a"], leaf)
        self.assertIs(got["nested"][1], leaf)

    def test_subclassed_members_still_take_the_general_path(self):
        class Rows(list): pass
        made = lowerer()
        rows = Rows([Ty("T")])
        got = made.subst({"rows": rows}, {"T": Ty("u8")})
        self.assertEqual(got["rows"], [Ty("u8")])
        self.assertIs(type(got["rows"]), list)

    def test_unchanged_types_are_not_substitutable(self):
        for kind in ir_module._SUBST_UNCHANGED:
            self.assertFalse(issubclass(kind, (Ty, list, dict)), kind)


class NodeWalkTest(unittest.TestCase):
    def test_every_nested_attribute_is_specialized(self):
        made, mapping = lowerer(), {"N": 4}
        def use(): return Node("name", TOKEN, "N", attrs={"resolved": Ty("usize")})
        found = {key: use() for key in ("child", "body", "else", "params", "arms", "fields", "deep")}
        root = Node("if", TOKEN, children=[found["child"]], attrs={
            "body": [Node("block", TOKEN, attrs={"body": [found["deep"]]}), found["body"]],
            "else": [found["else"]], "params": [found["params"]], "arms": [found["arms"]],
            "fields": {"f": found["fields"]}})
        made.node(root, mapping)
        for key, node in found.items():
            self.assertEqual((key, node.kind, node.children[0].value), (key, "cast", 4))

    def test_single_nested_attribute_is_enough_to_descend(self):
        for key in ("body", "else", "params", "arms", "fields"):
            made = lowerer()
            use = Node("name", TOKEN, "N", attrs={"resolved": Ty("usize")})
            root = Node("block", TOKEN, attrs={key: {"f": use} if key == "fields" else [use]})
            made.node(root, {"N": 9})
            self.assertEqual((key, use.kind, use.children[0].value), (key, "cast", 9))

    def test_visit_order_is_children_then_body_else_params_arms_fields(self):
        made, seen = lowerer(), []
        def mark(tag):
            node = Node("name", TOKEN, tag, attrs={"resolved": Ty("usize")})
            return node
        root = Node("if", TOKEN, children=[mark("child")], attrs={
            "fields": {"f": mark("fields")}, "arms": [mark("arms")], "params": [mark("params")],
            "else": [mark("else")], "body": [mark("body")]})
        visit = Lowerer.node
        def recording(n, mapping):
            if n.kind == "name": seen.append(n.value)
            visit(made, n, mapping)
        made.node = recording
        visit(made, root, {})
        self.assertEqual(seen, ["child", "body", "else", "params", "arms", "fields"])


class LiteralValidationTest(unittest.TestCase):
    def fault_line(self, function):
        with self.assertRaises(Fault) as raised:
            _validate_literals(function)
        self.assertEqual(raised.exception.diagnostic.code, "E103")
        return raised.exception.diagnostic.token.line

    def test_each_nested_position_is_validated(self):
        for line, place in enumerate(("children", "body", "else", "fields"), 1):
            bad = literal(300, "u8", line)
            holder = Node("record", TOKEN, attrs={"resolved": Ty("u8")})
            if place == "children": holder.children.append(bad)
            elif place == "fields": holder.attrs["fields"] = {"f": bad}
            else: holder.attrs[place] = [bad]
            function = Node("fn", TOKEN, "f", attrs={"body": [Node("block", TOKEN, attrs={"body": [holder]})]})
            self.assertEqual(self.fault_line(function), line, place)

    def test_first_failure_follows_children_body_else_fields(self):
        def holder(places):
            node = Node("record", TOKEN, children=[literal(1, "u8", 9)], attrs={"resolved": Ty("u8")})
            lines = {"children": 1, "body": 2, "else": 3, "fields": 4}
            for place in places:
                bad = literal(300, "u8", lines[place])
                if place == "children": node.children.append(bad)
                elif place == "fields": node.attrs["fields"] = {"f": bad}
                else: node.attrs[place] = [bad]
            return Node("fn", TOKEN, "f", attrs={"body": [node]})
        self.assertEqual(self.fault_line(holder(("fields", "else", "body", "children"))), 1)
        self.assertEqual(self.fault_line(holder(("fields", "else", "body"))), 2)
        self.assertEqual(self.fault_line(holder(("fields", "else"))), 3)
        self.assertEqual(self.fault_line(holder(("fields",))), 4)

    def test_negated_literal_and_valid_tree_pass(self):
        low = Node("prefix", TOKEN, "-", children=[literal(128, "i8", 1)], attrs={"resolved": Ty("i8")})
        _validate_literals(Node("fn", TOKEN, "f", attrs={"body": [low], "else": [], "fields": {}}))
        high = Node("prefix", TOKEN, "-", children=[literal(129, "i8", 5)], attrs={"resolved": Ty("i8")})
        self.assertEqual(self.fault_line(Node("fn", TOKEN, "f", attrs={"body": [high]})), 5)


if __name__ == "__main__":
    unittest.main()
