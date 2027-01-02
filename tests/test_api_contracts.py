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

    def test_stream_contracts_keep_short_read_and_progress_rules(self):
        root = Path(__file__).resolve().parents[1]
        for module, name, rule in (
                ("io_source", "Source", "For nonempty into, zero means EOF."),
                ("io_sink", "Sink", "must make progress or fail."),
                ("lines", "Source", "Return zero only at EOF.")):
            with self.subTest(module=module):
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(api(root / "core" / (module + ".crk"), as_json=True, contracts_only=True), 0)
                data = json.loads(output.getvalue())
                trait, = [item for item in data["items"] if item["kind"] == "trait" and item["name"] == name]
                self.assertIn(rule, trait["declaration"])
                self.assertEqual(trait["docs"], "")

    def test_method_docs_follow_the_signature_without_exposing_default_or_impl_bodies(self):
        source = """/// Top-level contract.
pub trait Tag {
    /// Read the tag.
    /// No side effects.
    fn get(self: ref Self) -> i32 {
        /// Hidden default detail.
        return 731
    }
}
pub type Data { bits: i32 }
impl Tag for Data {
    /// Use the stored tag.
    fn get(self: ref Self) -> i32 {
        /// Hidden implementation detail.
        return self.bits
    }
}
"""
        data = self.render(source, as_json=True)
        trait, record, implementation = data["items"]
        self.assertEqual(trait["docs"], "Top-level contract.")
        self.assertEqual(trait["declaration"], """pub trait Tag {
    /// Read the tag.
    /// No side effects.
    fn get(self: ref Self) -> i32 {
    }
}""")
        self.assertIn("/// Use the stored tag.\n    fn get", implementation["declaration"])
        text = self.render(source)
        self.assertEqual(text, "/// Top-level contract.\n" + "\n".join(
            item["declaration"] for item in (trait, record, implementation)) + "\n")
        for hidden in ("Hidden", "return", "731", "self.bits"):
            self.assertNotIn(hidden, text)
        self.assertNotIn("///", self.render(source, contracts_only=False))

    def test_trait_associated_type_has_its_own_documentation(self):
        source = """pub trait Read {
    /// The value returned by read.
    type Item
    /// Fetch one value.
    fn read(self: ref Self) -> Item
}
"""
        self.assertEqual(self.render(source), source)

    def test_generic_record_and_variant_docs_never_move_to_a_different_member(self):
        source = """pub type Packet(comptime T: Type) {
    /// Internal layout.
    private size: usize
    /// Public field.
    align(8) offset: i32
    /// Detached.

    data: T
}
pub enum Mode {
    /// No negotiation.
    Any,
    /// Requires agreement.
    Strict,
}
"""
        text = self.render(source)
        self.assertIn("/// Public field.\n    align(8) offset: i32", text)
        self.assertIn("/// No negotiation.\n    Any,", text)
        self.assertIn("/// Requires agreement.\n    Strict,", text)
        for hidden in ("Internal layout.", "private", "size:", "Detached."):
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
