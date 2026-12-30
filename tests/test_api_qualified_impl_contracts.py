"""Contract items for impls whose header names a trait or type through a namespace.

These read the source through the parser alone, as _contracts does, so no
imported module has to exist on disk.
"""
import unittest

from crank_lang.tooling.module_api import _contracts


SOURCE = """trait Value { fn get(self: ref Self) -> i32 }
pub trait Shown { fn show(self: ref Self) -> i32 }
pub type Meter { reading: i32 }
type Inner { reading: i32 }

impl ns.Value for Meter { fn get(self: ref Self) -> i32 { return 4913 } }
impl ns.Meter for i32 { fn get(self: ref Self) -> i32 { return 4914 } }
impl ns.Shown for Inner { fn show(self: ref Self) -> i32 { return 4915 } }
impl Shown for Meter { fn show(self: ref Self) -> i32 { return 4916 } }
"""


class QualifiedImplTests(unittest.TestCase):
    def impls(self, source):
        return [item for item in _contracts(source) if item["kind"] == "impl"]

    def test_namespace_member_is_not_taken_for_a_local_name(self):
        items = self.impls(SOURCE)
        # ns.Value is not the private local Value; ns.Meter is not the public local Meter.
        self.assertEqual([item["name"] for item in items], ["ns.Value for Meter", "Shown for Meter"])
        qualified = items[0]["declaration"]
        self.assertTrue(qualified.startswith("impl ns.Value for Meter {"), qualified)
        self.assertIn("fn get(self: ref Self) -> i32", qualified)
        for item in items:
            for hidden in ("return", "4913", "4914", "4915", "4916", "Inner"):
                self.assertNotIn(hidden, item["declaration"])

    def test_unqualified_private_names_still_hide_the_impl(self):
        source = SOURCE + "impl Value for Meter { fn get(self: ref Self) -> i32 { return 4917 } }\n"
        self.assertEqual([item["name"] for item in self.impls(source)], ["ns.Value for Meter", "Shown for Meter"])

    def test_public_items_keep_their_order_and_shape(self):
        items = list(_contracts(SOURCE))
        self.assertEqual([(item["kind"], item["name"]) for item in items], [
            ("trait", "Shown"), ("type", "Meter"),
            ("impl", "ns.Value for Meter"), ("impl", "Shown for Meter"),
        ])
        for item in items:
            self.assertEqual(set(item), {"kind", "name", "docs", "declaration"})


if __name__ == "__main__":
    unittest.main()
