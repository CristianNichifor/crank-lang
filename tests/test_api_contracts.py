"""Public signatures and adjacent documentation, independent of interface hashes."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.tooling.module_api import api


class ContractViewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "lib.crk"

    def render(self, source, *, as_json=False, contracts_only=True):
        self.file.write_text(source)
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(api(self.file, as_json=as_json, contracts_only=contracts_only), 0)
        return json.loads(output.getvalue()) if as_json else output.getvalue()

    def test_public_signatures_and_adjacent_docs(self):
        source = """/// Internal description.
fn hidden() {}
/// Package description.
pub(package) fn local_only() {}
/// Detached.

pub const LIMIT: i32 = 1234
/// Return the input.
/// Works for `T`.
pub fn keep(comptime T: Type, value: T) -> T {
    // Implementation details.
    return value
}
export fn count() -> i32 { return LIMIT }
"""
        data = self.render(source, as_json=True)
        self.assertEqual(data, {
            "format": "crank.api-contracts.v1", "module": "lib",
            "items": [
                dict(kind="const", name="LIMIT", declaration="pub const LIMIT: i32", docs=""),
                dict(kind="fn", name="keep", declaration="pub fn keep(comptime T: Type, value: T) -> T",
                     docs="Return the input.\nWorks for `T`."),
                dict(kind="fn", name="count", declaration="export fn count() -> i32", docs=""),
            ],
        })
        self.assertEqual(self.render(source), """pub const LIMIT: i32
/// Return the input.
/// Works for `T`.
pub fn keep(comptime T: Type, value: T) -> T
export fn count() -> i32
""")

    def test_field_boundaries_and_default_method(self):
        source = """type Internal { number: i32 }
pub type Data {
    private bits: Internal
    align(8) first: i32
    private align(8) storage: [2]i32
    last: i32
}
pub trait Tag {
    fn get(self: ref Self) -> i32 { return 462 }
}
"""
        text = self.render(source)
        self.assertIn("align(8) first: i32", text)
        self.assertIn("last: i32", text)
        self.assertIn("fn get(self: ref Self) -> i32", text)
        for hidden in ("Internal", "bits", "private", "storage", "462", "return"):
            self.assertNotIn(hidden, text)

    def test_generic_body_still_counts_for_canonical_hash(self):
        source = "pub fn number(comptime T: Type) -> i32 { return 1 }\n"
        changed = source.replace("return 1", "return 2")
        self.assertEqual(self.render(source, as_json=True), self.render(changed, as_json=True))
        before = self.render(source, as_json=True, contracts_only=False)
        after = self.render(changed, as_json=True, contracts_only=False)
        self.assertNotEqual(before["hash"], after["hash"])

    def test_cli_and_invalid_module(self):
        command = [sys.executable, Path(__file__).resolve().parents[1] / "crank",
                   "api", self.file, "--contracts-only", "--json"]
        self.file.write_text("fn hidden() {}\n")
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["items"], [])
        self.file.write_text("pub fn broken() -> i32 { return false }\n")
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
