"""Structural annotations can share unchanged Ty objects after substitution."""
import unittest
from unittest.mock import Mock

from crank_lang.frontend.frontend import Token, Ty
from crank_lang.ir.ir import ADDRESS_WORD, Lowerer
from crank_lang.semantics.affine import Affine


class StructuralSubstitutionTests(unittest.TestCase):
    def setUp(self):
        self.worker = Lowerer.__new__(Lowerer)
        self.worker.token = Token("name", "x", 0, 1, 1, 1, "types.crk")
        self.worker._erase_raw_pointers = True

    def test_repeated_annotations_share_only_immutable_types(self):
        ty = Ty("slice", Ty("array", Ty("u8"), 4))
        attrs = {"resolved": ty, "types": [ty, Ty("buffer", ty)]}
        for mapping in ({}, {"Other": Ty("u32")}):
            result = self.worker.subst(attrs, mapping)
            self.assertIsNot(result, attrs)
            self.assertIsNot(result["types"], attrs["types"])
            self.assertIs(result["resolved"], ty)
            for before, after in zip(attrs["types"], result["types"]):
                self.assertIs(after, before)

    def test_nested_changes_rebuild_the_enclosing_types(self):
        for inner, expected in (
            (Ty("Ptr", Ty("u8")), ADDRESS_WORD),
            (Ty("T"), Ty("u32")),
            (Ty("array", Ty("u8"), Affine(0, (("N", 1),))), Ty("array", Ty("u8"), 3)),
        ):
            outer = Ty("slice", Ty("array", inner, 4))
            actual = self.worker.subst(outer, {"T": Ty("u32"), "N": 3})
            self.assertEqual(actual, Ty("slice", Ty("array", expected, 4)))
            self.assertIs(outer.elem.elem, inner)

    def test_vectors_and_applications_still_resolve_at_each_use(self):
        self.worker.data = Mock()
        for inner in (Ty("@simd.Vector", Ty("i32"), 4), Ty("Box", args=(Ty("i32"),))):
            resolved = self.worker.data.resolve.return_value = Ty("Concrete")
            for _ in range(2):
                result = self.worker.subst(Ty("slice", inner), {})
                self.assertIs(result.elem, resolved)
            self.assertEqual(self.worker.data.resolve.call_count, 2)
            for call in self.worker.data.resolve.call_args_list:
                self.assertEqual(call.args[0], inner)
                self.assertIs(call.args[1].token, self.worker.token)
            self.worker.data.reset_mock()
