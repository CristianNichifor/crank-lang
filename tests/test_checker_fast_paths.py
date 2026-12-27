"""Checker diagnostics and scope lookup at the scalar and binding boundaries."""
import unittest

from crank_lang.frontend.frontend import Binding, FailedBinding, Fault, Node, Ty, compile_source


class CheckerFastPaths(unittest.TestCase):
    def setUp(self):
        _, _, self.checker, diagnostics = compile_source("fn main() {}")
        self.assertEqual(diagnostics, [])
        self.site = self.checker.program.children[0]

    def test_scalar_names_with_type_structure_keep_their_diagnostics(self):
        self.checker.valid_type(Ty("i32"), self.site)
        for ty, code in (
            (Ty("i32", args=(Ty("bool"),)), "E130"),
            (Ty("i32", Ty("ref", Ty("bool"))), "E172"),
            (Ty("i32", Ty("Arena"), "id"), "E172"),
        ):
            with self.subTest(ty=repr(ty)):
                with self.assertRaises(Fault) as caught:
                    self.checker.valid_type(ty, self.site)
                self.assertEqual(caught.exception.diagnostic.code, code)
                self.assertIs(caught.exception.diagnostic.token, self.site.token)

    def test_scalar_name_can_still_require_record_validation(self):
        self.checker.records["i32"] = Node("type", self.site.token, "i32", attrs={"c_opaque": True})
        with self.assertRaises(Fault) as caught:
            self.checker.valid_type(Ty("i32"), self.site)
        self.assertEqual(caught.exception.diagnostic.code, "E213")

    def test_lookup_preserves_inner_and_outer_bindings(self):
        outer = Binding(Ty("i32"), False)
        inner = Binding(Ty("bool"), False)
        failed = FailedBinding("value", self.site.token)
        self.checker.scopes = [{"value": outer}, {"value": inner}, {}]
        self.assertIs(self.checker.lookup("value", self.site), inner)
        self.checker.scopes.pop(-2)
        self.assertIs(self.checker.lookup("value", self.site), outer)
        self.checker.scopes[-1]["value"] = failed
        self.assertIs(self.checker.lookup("value", self.site), failed)
