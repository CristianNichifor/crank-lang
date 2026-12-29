"""The editor retains independent headers and no body-only metadata."""
import unittest

from crank_lang.frontend.error_handlers import text_declaration
from crank_lang.frontend.frontend import Node, Token, Ty, clone_ast
from crank_lang.tooling.lsp_index import FAULTY, GENERIC, PLAIN, _outside, _Sink
from crank_lang.tooling.lsp_server import Server, _outline, signature


class CaptureHeaders(unittest.TestCase):
    def setUp(self):
        self.token = Token("name", "f", 0, 1, 1, 1, "main")
        self.sink = _Sink({"main": "f"}, "main", frozenset())

    def test_function_header_for_comptime_and_hover_omits_body_links(self):
        parameter = Node("param", self.token, "data", attrs={
            "comptime": False, "mutable": False, "readonly": True, "type": Ty("i32"),
            "binding": 18})
        function = Node("fn", self.token, "m1__f", [Node("call", self.token)], {
            "display_name": "f", "params": [parameter], "return": Ty("i32"), "mut_return": True,
            "constraints": ["Trait"], "foreign": False, "using": None})
        function.attrs["checked_body"] = function
        header = clone_ast(_outside(function))
        self.assertEqual(signature(header), signature(function))
        self.assertFalse(header.children)
        self.assertNotIn("checked_body", header.attrs)
        self.assertNotIn("binding", header.attrs["params"][0].attrs)
        function.attrs["constraints"].clear()
        parameter.attrs["readonly"] = False
        self.assertEqual(header.attrs["constraints"], ["Trait"])
        self.assertTrue(header.attrs["params"][0].attrs["readonly"])

    def test_plain_and_generic_share_only_same_postcheck_record(self):
        field = Node("field", self.token, "x", attrs={"type": Ty("i32"), "private": True})
        record = Node("type", self.token, "Foo", [field], {"type_params": ["T"]})
        fn = Node("fn", self.token, "foo", attrs={"params": [], "return": Ty("i32")})
        program = Node("program", self.token, children=[record, fn])
        self.sink.declared(program)
        field.attrs["type"] = fn.attrs["return"] = Ty("bool")
        generated = Node("type", self.token, "Foo")
        program.children = [fn, generated, record]
        forms = clone_ast(self.sink.forms(program, False))
        self.assertIs(forms[GENERIC][0], forms[PLAIN][2])
        self.assertIsNot(forms[GENERIC][0], forms[PLAIN][1])
        self.assertEqual(_outline(forms[GENERIC][0]), _outline(record))
        self.assertNotEqual(_outline(forms[FAULTY][0]), _outline(record))
        self.assertNotEqual(signature(forms[GENERIC][1]), signature(forms[PLAIN][0]))
        self.assertEqual(forms[PLAIN][2].attrs["type_params"], ["T"])
        self.assertEqual(Server._record_items(forms[PLAIN][2], "other", str), {})
        field.attrs.clear()
        self.assertEqual(str(forms[PLAIN][2].children[0].attrs["type"]), "bool")

    def test_generated_error_text_uses_snapshot_message(self):
        variant = Node("variant", self.token, "Missing", attrs={"message": "no data"})
        enum = Node("enum", self.token, "Problem", [variant], {"error_enum": True})
        captured = clone_ast(_outside(enum))
        self.assertTrue(captured.attrs["error_enum"])
        for name in ("error_message", "error_name"):
            helper = text_declaration(name, captured)
            self.assertEqual(helper, text_declaration(name, enum))
            header = clone_ast(_outside(helper))
            self.assertTrue(header.attrs["error_text"])
            self.assertEqual(signature(header), signature(helper))
            self.assertFalse(header.children)
