"""crank api --contracts-only lists the trait implementations importers can use."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.module_api import api


SOURCE = """pub trait Value { fn get(self: ref Self) -> i32 }
trait Hidden { fn peek(self: ref Self) -> i32 }
pub type Meter { reading: i32 }
type Inner { reading: i32 }

/// Reads the meter.
impl Value for Meter {
    fn get(self: ref Self) -> i32 { return self.reading + 4910 }
}
impl Equal for Meter from fields
impl Hidden for Meter { fn peek(self: ref Self) -> i32 { return 4911 } }
impl Value for Inner { fn get(self: ref Self) -> i32 { return 4912 } }
impl Equal for Inner from fields

pub fn read(meter: ref Meter) -> i32 { return meter.reading }
"""


class ContractImplTests(unittest.TestCase):
    def render(self, source, *, as_json=False):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        file = Path(folder.name) / "lib.crk"
        file.write_text(source)
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(api(file, as_json=as_json, contracts_only=True), 0)
        return json.loads(output.getvalue()) if as_json else output.getvalue()

    def test_impls_of_public_names_are_contract_items(self):
        data = self.render(SOURCE, as_json=True)
        self.assertEqual(data["format"], "crank.api-contracts.v1")
        self.assertEqual([(item["kind"], item["name"]) for item in data["items"]], [
            ("trait", "Value"), ("type", "Meter"),
            ("impl", "Value for Meter"), ("impl", "Equal for Meter"),
            ("fn", "read"),
        ])
        value, derived = (item for item in data["items"] if item["kind"] == "impl")
        self.assertEqual(set(value), {"kind", "name", "docs", "declaration"})
        self.assertEqual(value["docs"], "Reads the meter.")
        self.assertIn("fn get(self: ref Self) -> i32", value["declaration"])
        self.assertTrue(value["declaration"].startswith("impl Value for Meter {"))
        self.assertEqual(derived["declaration"], "impl Equal for Meter from fields")

    def test_bodies_and_private_subjects_stay_out(self):
        text = self.render(SOURCE)
        self.assertIn("/// Reads the meter.\nimpl Value for Meter {", text)
        self.assertIn("impl Equal for Meter from fields\n", text)
        for hidden in ("Hidden", "Inner", "peek", "4910", "4911", "4912", "return"):
            self.assertNotIn(hidden, text)

    def test_module_without_public_subject_lists_no_impl(self):
        source = "type Inner { n: i32 }\nimpl Equal for Inner from fields\npub fn one() -> i32 { return 1 }\n"
        items = self.render(source, as_json=True)["items"]
        self.assertEqual([item["kind"] for item in items], ["fn"])


if __name__ == "__main__":
    unittest.main()
