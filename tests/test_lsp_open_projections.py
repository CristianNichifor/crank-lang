"""Declaration snapshots and included variants for one editor module check."""
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, Token, Ty, clone_ast
from crank_lang.tooling.lsp_index import FAULTY, GENERIC, PLAIN, IndexStore, _Sink, _detach_headers
from crank_lang.tooling.lsp_server import Server


class OpenProjections(unittest.TestCase):
    def setUp(self):
        self.sink = _Sink({"main": "f", "dep": "X"}, "main", frozenset())
        self.token = Token("name", "f", 0, 1, 1, 1, "main")
        self.param = Node("param", self.token, "arg", attrs={"type": Ty("i32")})
        self.fn = Node("fn", self.token, "f", attrs={"params": [self.param], "return": Ty("i32")})
        self.program = Node("program", self.token, children=[self.fn])

    def part(self, forms):
        capture = self.sink, forms, False, ()
        return IndexStore._part("main", None, {"dep": object()}, None, capture)

    def test_detach_keeps_projections_and_copies_mutable_links_as_one_graph(self):
        constraints = [self.token]
        self.fn.attrs["constraints"] = constraints
        self.param.attrs["dyn_trait"] = constraints
        self.sink.declared(self.program)
        self.fn.attrs["return"] = Ty("bool")
        forms = self.sink.forms(self.program, False)
        expected = clone_ast(forms)
        early, plain = forms[FAULTY][0], forms[PLAIN][0]
        self.assertIsNot(early, plain)
        actual = _detach_headers(forms)
        self.assertIs(actual[FAULTY][0], early)
        self.assertIs(actual[GENERIC][0], early)
        self.assertIs(actual[PLAIN][0], plain)
        self.assertIs(early.attrs["constraints"], plain.attrs["params"][0].attrs["dyn_trait"])
        self.assertIs(early.token, plain.attrs["constraints"][0])
        self.assertIs(early.token, plain.attrs["params"][0].token)
        constraints.clear()
        self.token.start = 100
        self.param.attrs.clear()
        self.assertEqual(actual, expected)

    def test_wide_record_needs_no_second_set_of_nodes(self):
        fields = [Node("field", self.token, f"v{i}", attrs={"type": Ty("i32")}) for i in range(128)]
        self.program.children = [Node("type", self.token, "Row", fields)]
        self.sink.declared(self.program)
        with patch("crank_lang.tooling.lsp_index._outside", side_effect=AssertionError("reprojected row")):
            forms = self.sink.forms(self.program, False)

        def identities(headers):
            return {id(n) for form in headers for h in form for n in (h, *h.children)}

        original = identities(forms)
        copied = clone_ast(forms)
        self.assertEqual(len(identities(copied) - original), 129)
        captured = _detach_headers(forms)
        self.assertEqual(identities(captured), original)
        self.assertEqual(captured, copied)
        self.assertIsNot(captured[PLAIN][0].children[0].token, self.token)

    def test_one_independent_snapshot_and_one_index_for_unchanged_views(self):
        self.sink.declared(self.program)
        self.param.attrs["binding"] = 42  # Body-only metadata.
        forms = clone_ast(self.sink.forms(self.program, False))
        self.assertIs(forms[FAULTY], forms[GENERIC])
        self.assertIs(forms[GENERIC], forms[PLAIN])
        self.token.start = 7
        self.param.attrs.clear()
        self.assertEqual(forms[PLAIN][0].token.start, 0)
        self.assertEqual(forms[PLAIN][0].attrs["params"][0].attrs, {"type": Ty("i32")})
        with patch.object(Server, "_index_declarations", wraps=Server._index_declarations) as index:
            held = self.part(forms)
            index.assert_not_called()
            self.assertIs(held.own.index(FAULTY), held.own.index(PLAIN))
            self.assertIs(held.own.index(GENERIC), held.own.index(PLAIN))
            self.assertIs(held.own.show(0, FAULTY), held.own.show(0, PLAIN))
            self.assertEqual(index.call_count, 1)

    def test_replaced_recursive_constraints_are_never_compared(self):
        before, after = [], []
        before.append(before)
        after.append(after)
        self.fn.attrs["constraints"] = before
        self.sink.declared(self.program)
        self.fn.attrs["constraints"] = after
        forms = self.sink.forms(self.program, False)
        self.assertIs(forms[FAULTY][0].attrs["constraints"], before)
        self.assertIs(forms[PLAIN][0].attrs["constraints"], after)

    def test_changed_parameter_and_generated_copy_keep_their_own_views(self):
        self.sink.declared(self.program)
        generated = clone_ast(self.fn)
        self.param.attrs["readonly"] = True
        self.program.children.insert(0, generated)
        forms = self.sink.forms(self.program, False)
        self.assertIsNot(forms[GENERIC][0], forms[PLAIN][0])
        self.assertIsNot(forms[GENERIC][0], forms[PLAIN][1])
        self.assertNotIn("readonly", forms[GENERIC][0].attrs["params"][0].attrs)
        self.assertTrue(forms[PLAIN][1].attrs["params"][0].attrs["readonly"])

    def test_included_variant_is_indexed_once_and_retains_its_source(self):
        token = Token("name", "X", 0, 1, 1, 1, "dep")
        variant = Node("variant", token, "X")
        self.program.children = [Node("enum", self.token, "f", [variant])]
        self.sink.declared(self.program)
        with patch.object(Server, "_index_declarations", wraps=Server._index_declarations) as index:
            held = self.part(self.sink.forms(self.program, False))
            self.assertEqual(index.call_count, 1)
        for included in held.part.included:
            self.assertEqual(included["dep"][0][-1], ("dep", 0, 1))

    def test_unchanged_parameters_skip_projection_but_new_metadata_rebuilds(self):
        self.fn.attrs["using"] = None
        self.sink.declared(self.program)
        self.param.attrs["binding"] = 1  # Not displayed in any header.
        with patch("crank_lang.tooling.lsp_index._member", side_effect=AssertionError("copied member")):
            unchanged = self.sink.forms(self.program, False)
        self.assertIs(unchanged[FAULTY], unchanged[PLAIN])
        del self.fn.attrs["using"]
        self.assertNotIn("using", self.sink.forms(self.program, False)[PLAIN][0].attrs)
        self.fn.attrs["using"] = None
        self.param.attrs["readonly"] = True
        changed = self.sink.forms(self.program, False)
        self.assertTrue(changed[PLAIN][0].attrs["params"][0].attrs["readonly"])
        self.assertNotIn("readonly", changed[FAULTY][0].attrs["params"][0].attrs)
        self.fn.attrs["params"] = []
        self.assertEqual(self.sink.forms(self.program, False)[PLAIN][0].attrs["params"], [])
        del self.fn.attrs["params"]
        self.assertNotIn("params", self.sink.forms(self.program, False)[PLAIN][0].attrs)

    def test_member_change_after_declaration_only_affects_checked_forms(self):
        field = Node("field", self.token, "f", attrs={"private": False})
        self.program.children = [Node("type", self.token, "f", [field])]
        self.sink.declared(self.program)
        field.attrs["private"] = True
        forms = self.sink.forms(self.program, False)
        self.assertIsNot(forms[FAULTY], forms[GENERIC])
        self.assertIs(forms[GENERIC], forms[PLAIN])
        self.assertFalse(forms[FAULTY][0].children[0].attrs["private"])
        self.assertTrue(forms[PLAIN][0].children[0].attrs["private"])
