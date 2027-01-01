"""Checker-local storage and capability work, including binder changes."""
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Checker, Fault, Node, Ty, compile_source


class StorageWork(unittest.TestCase):
    def setUp(self):
        _, _, self.checker, diagnostics = compile_source("""type Leaf { value: i32 }
type Pair { left: Leaf, right: Leaf }
type Box(comptime T: Type) { value: T }
fn main() {}
""")
        self.assertEqual(diagnostics, [])
        self.site = self.checker.functions["main"]

    def test_one_resolution_per_distinct_record_including_generic_application(self):
        c = self.checker
        element = Ty("Box", args=(Ty("Pair"),))
        with patch.object(c, "nominal_declaration", wraps=c.nominal_declaration) as resolve, \
                patch.object(c, "_storage_graph", wraps=c._storage_graph) as graph:
            for _ in range(10):
                self.assertEqual(c.buffer_element_kind(element, self.site), "copy")
            self.assertEqual(graph.call_count, 1)
            self.assertEqual([call.args[0] for call in resolve.call_args_list],
                             [element, Ty("Pair"), Ty("Leaf")])

    def test_plain_scalars_skip_graph_but_malformed_arguments_still_fail(self):
        c = self.checker
        with patch.object(c, "_storage_graph", wraps=c._storage_graph) as graph:
            for name in ("bool", "i32", "u8", "usize", "f64"):
                self.assertEqual(c.buffer_element_kind(Ty(name), self.site), "copy")
            graph.assert_not_called()
            with self.assertRaises(Fault) as caught:
                c.buffer_element_kind(Ty("u8", args=(Ty("i32"),)), self.site)
            self.assertEqual(caught.exception.diagnostic.code, "E130")

    def test_completed_graph_is_scoped_to_type_binders(self):
        c = self.checker
        self.assertEqual(c.buffer_element_kind(Ty("Pair")), "copy")
        c.generics = {"Leaf"}
        self.assertEqual(c.buffer_element_kind(Ty("Pair")), "dependent")
        c.generics = set()
        self.assertEqual(c.buffer_element_kind(Ty("Pair")), "copy")

    def test_payload_policy_and_new_declarations_invalidate_capability_answers(self):
        c = self.checker
        token = self.site.token
        payload = Node("variant", token, "Some", attrs={"type": Ty("Handle")})
        c.records["Choice"] = Node("enum", token, "Choice", [payload])
        ty = Ty("Choice")
        with patch.object(Checker, "_find_capability", autospec=True,
                          side_effect=Checker._find_capability) as walk:
            for _ in range(10):
                self.assertFalse(c.capability_type(ty, payloads=True))
                self.assertFalse(c.capability_type(Ty("slice", ty), payloads=True))
            self.assertEqual(walk.call_count, 1)
            field = Node("field", token, "id", attrs={"type": Ty("i32"), "private": True})
            c.records["Handle"] = Node("type", token, "Handle", [field], {"capability": True})
            self.assertFalse(c.capability_type(ty))
            self.assertTrue(c.capability_type(ty, payloads=True))
            self.assertEqual(walk.call_count, 3)
            for _ in range(2):
                with self.assertRaises(Fault) as caught:
                    c.buffer_element_kind(ty, self.site)
                self.assertEqual(caught.exception.diagnostic.code, "E144")
            self.assertEqual(walk.call_count, 3)
