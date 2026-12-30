"""One C layout query and one ABI check may each reuse their completed walks."""
from collections import Counter
from types import SimpleNamespace
import unittest

from crank_lang.frontend.c_interop import (
    c_record_layout, c_field_layout, validate_c_layout, validate_vector_boundaries)
from crank_lang.frontend.frontend import Fault, Node, Ty


def record(name, *types):
    fields = [Node("field", None, f"field{i}", attrs={"type": ty}) for i, ty in enumerate(types)]
    return Node("type", None, name, fields, {"c_layout": True})


class Records(dict):
    def __init__(self):
        super().__init__()
        self.reads = Counter()

    def get(self, name, default=None):
        self.reads[name] += 1
        return super().get(name, default)


def layers(count):
    records = Records()
    root = records["Leaf"] = record("Leaf", Ty("u8"))
    for number in range(count):
        name = f"Layer{number}"
        nested = Ty(root.value)
        root = records[name] = record(name, nested, nested)
    return records, root


class LayoutReuse(unittest.TestCase):
    def test_shared_fields_layout_one_lookup_per_nested_record(self):
        records, root = layers(12)
        self.assertEqual(c_record_layout(root, records), (4096, 1, [0, 2048]))
        self.assertEqual(records.reads, Counter(set(records) - {root.value}))

    def test_alignment_is_local_to_the_parent_and_edits_take_effect(self):
        records, root = layers(1)
        root.children[0].attrs["align"] = 16
        root.children[1].attrs["type"] = Ty("array", Ty("Leaf"), 3)
        self.assertEqual(c_record_layout(root, records), (16, 16, [0, 1]))
        records["Leaf"] = record("Leaf", Ty("u64"))
        self.assertEqual(c_record_layout(root, records), (32, 16, [0, 8]))
        self.assertEqual(c_field_layout(Ty(root.value), records), (32, 16))

    def test_pointer_cycle_is_finite_and_by_value_cycle_is_refused(self):
        records, root = layers(2)
        field = records["Leaf"].children[0]
        field.attrs["type"] = Ty("Ptr", args=(Ty(root.value),))
        self.assertEqual(validate_c_layout(root, records), (32, 8, [0, 16]))
        field.attrs["type"] = Ty("array", Ty(root.value), 2)
        self.assertIsNone(c_record_layout(root, records))
        with self.assertRaises(Fault) as caught:
            validate_c_layout(root, records)
        self.assertEqual(caught.exception.diagnostic.code, "E213")
        self.assertEqual(caught.exception.diagnostic.message, "Recursive by-value field in Layer1")

    def test_shared_signatures_and_fields_have_one_vector_walk(self):
        records, root = layers(12)
        typ = Ty(root.value)
        functions = {i: Node("fn", None, attrs={
            "foreign": True, "params": [Node("param", None, attrs={"type": typ})], "return": typ})
            for i in range(20)}
        errors = []
        checker = SimpleNamespace(records=records, functions=functions, fail=lambda *d: errors.append(d))
        validate_vector_boundaries(checker)
        self.assertEqual(errors, [])
        self.assertEqual(records.reads, Counter([*records, "u8"]))

        records["Leaf"].attrs["simd_shape"] = "vector"
        validate_vector_boundaries(checker)
        code, message, site = errors[0]
        self.assertEqual((code, message), ("E389", "A SIMD vector cannot cross the C ABI"))
        self.assertIs(site, functions[0].attrs["params"][0])
        self.assertIs(errors[1][2], functions[0])
        self.assertIs(errors[-1][2], root.children[-1])
