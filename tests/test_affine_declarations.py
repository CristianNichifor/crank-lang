"""Ownership and capability propagation through shared record declarations."""
from collections import Counter
import unittest

from crank_lang.frontend.frontend import Node, Ty
from crank_lang.semantics.ownership import affine, owns


def record(*types, kind="type", private=False, **attrs):
    fields = [Node("field", None, attrs={"type": ty, "private": private}) for ty in types]
    return Node(kind, None, children=fields, attrs=attrs)


class AffineDeclarations(unittest.TestCase):
    def test_shared_fields_visit_each_declaration_once(self):
        class Records(dict):
            def __getitem__(self, key):
                visits[key] += 1
                return super().__getitem__(key)

        visits = Counter()
        records = Records(Leaf=record(Ty("bool")))
        root = Ty("Leaf")
        for i in range(12):
            name = f"Layer{i}"
            records[name] = record(root, Ty("array", root, 2))
            root = Ty(name)
        self.assertFalse(affine(root, records))
        self.assertEqual(visits, Counter(records.keys()))

    def test_deep_nested_enums_do_not_use_the_python_call_stack(self):
        records = {"Leaf": record(Ty("bool"))}
        root = Ty("Leaf")
        for i in range(1500):
            name = f"Layer{i}"
            records[name] = record(root, kind="enum")
            root = Ty(name)
        self.assertFalse(affine(root, records))
        records["Leaf"].attrs["drop"] = True
        self.assertTrue(affine(root, records))

    def test_tokens_are_affine_without_being_owners(self):
        for attrs in ({"capability": True}, {"base_atomic": True}, {"intrinsic": True}):
            with self.subTest(attrs=attrs):
                records = {"Token": record(Ty("bool"), private=True, **attrs),
                           "Pair": record(Ty("bool"), Ty("Token")),
                           "Choice": record(Ty("array", Ty("Pair"), 3), kind="enum")}
                self.assertTrue(affine(Ty("Choice"), records))
                self.assertFalse(owns(Ty("Choice"), records))
                records["Token"] = record(**attrs)
                self.assertFalse(affine(Ty("Choice"), records))

    def test_only_owners_propagate_through_other_declarations(self):
        records = {"Hidden": record(Ty("bool"), private=True, capability=True),
                   "Wrapped": record(Ty("Hidden"), kind="opaque")}
        self.assertFalse(affine(Ty("Wrapped"), records))
        records["Hidden"].attrs["drop"] = True
        self.assertTrue(affine(Ty("Wrapped"), records))
        self.assertTrue(owns(Ty("Wrapped"), records))

    def test_handles_and_borrows_do_not_propagate_ownership(self):
        heap = Ty("buffer", Ty("u8"))
        records = {"Pack": record(Ty("ref", heap), Ty("slice", heap), Ty("u32", heap, "id"))}
        self.assertFalse(affine(Ty("Pack"), records))
        self.assertFalse(owns(Ty("Pack"), records))
        records["Pack"] = record(Ty("array", heap, 2))
        self.assertTrue(owns(Ty("Pack"), records))
        self.assertTrue(affine(Ty("Pack"), records))
