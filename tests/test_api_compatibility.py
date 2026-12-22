"""Public module comparisons, including facts omitted by plain text diffs."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CRANK = Path(__file__).resolve().parents[1] / "crank"


class CompatibilityTests(unittest.TestCase):
    def compare(self, before, after, *flags, status=1, human=False):
        with tempfile.TemporaryDirectory() as root:
            old, new = (Path(root) / name / "lib.crk" for name in ("old", "new"))
            for path, text in ((old, before), (new, after)):
                path.parent.mkdir()
                path.write_text(text + "\n")
            command = [sys.executable, CRANK, "api", new, "--compare", old, *flags]
            if not human:
                command.append("--json")
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(result.returncode, status, result.stdout + result.stderr)
            if human:
                return result.stdout
            data = json.loads(result.stdout)
            self.assertEqual(data["format"], "crank.api-comparison.v1")
            return data

    def test_removed_and_added_public_names_and_changed_signature(self):
        old = "pub fn z() {}\npub fn f(x: i32) {}"
        new = "pub fn f(x: u32) {}\npub fn a() {}"
        report = self.compare(old, new)
        self.assertEqual(report["level"], "breaking")
        self.assertEqual([(c["name"], c["level"]) for c in report["changes"]],
                         [("a", "additive"), ("f", "review"), ("z", "breaking")])
        text = self.compare(old, new, human=True)
        self.assertIn("- pub fn f(x: i32)", text)
        self.assertIn("+ pub fn f(x: u32)", text)
        self.assertIn("breaking z removed", text)

    def test_c_export_and_package_access(self):
        old = "export fn value() -> i32 { return 1 }\npub fn read() {}"
        new = old.replace("export", "pub").replace("pub fn read", "pub(package) fn read")
        changes = self.compare(old, new)["changes"]
        self.assertEqual([(c["old_access"], c["new_access"], c["level"]) for c in changes],
                         [("pub", "package", "breaking"), ("export", "pub", "breaking")])

    def test_format_private_code_and_simple_additions(self):
        old = "pub fn a() {}\nfn hidden() {}"
        new = "// note\npub fn a( ) { }"
        self.assertEqual(self.compare(old, new, status=0)["changes"], [])
        self.assertEqual(self.compare(old, new + "\npub fn b() {}", status=0)["level"], "additive")

    def test_adding_a_trait_requirement_needs_review(self):
        data = self.compare("pub trait Tag {}", "pub trait Tag { fn get(self: ref Self) -> i32 }")
        self.assertEqual(data["level"], "review")
        self.assertEqual(data["changes"][0]["name"], "Tag")

    def test_borrow_origin_can_change_without_a_signature_change(self):
        old = "pub fn pick(a: []u8, b: []u8) -> []u8 { return a }"
        new = old.replace("return a", "return b")
        self.assertIn("borrow", self.compare(old, new)["changes"][0]["groups"])
        self.assertEqual(self.compare(old, new, "--declared", status=0)["level"], "unchanged")

    def test_may_effects_track_new_arithmetic_trap(self):
        old = "pub fn f(x: i32) -> i32 { return x }"
        new = old.replace("return x", "return x + 1")
        self.assertIn("inferred_effects", self.compare(old, new, "--effects")["changes"][0]["groups"])

    def test_exact_snapshot_and_compatibility_are_exclusive(self):
        self.compare("", "", "--check", "saved.txt", status=2, human=True)
