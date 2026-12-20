"""Descriptions require an explicit implementation in the declaring module."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import ParseCache, compile_path


ROOT = Path(__file__).resolve().parent


def diagnostics(path, cache=None):
    try:
        return compile_path(path, parse_cache=cache)[2]
    except Fault as fault:
        return [fault.diagnostic]


class DerivedDescribeTests(unittest.TestCase):
    def test_derivation_sites(self):
        for case, code, message, line in (
            ("field", "E223", "Field label of Event.Point has type f32", 3),
            ("bound", "E223", "Field value of Key has type K", 3),
            ("trait", "E220", "requires Describe from core:format", 4),
        ):
            with self.subTest(case=case):
                errors = diagnostics(ROOT / "reject" / f"traits-derived-describe-{case}.crk")
                self.assertEqual(len(errors), 1, errors)
                self.assertEqual(errors[0].code, code)
                self.assertIn(message, errors[0].message)
                self.assertEqual(errors[0].token.line, line)

    def test_private_fields_require_the_declaring_module_to_opt_in(self):
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / "main.crk"
            library = entry.with_name("model.crk")
            model = """import "core:format"
pub type Data { hidden: bool }
pub fn make() -> Data { return Data { hidden: true } }
"""
            client = """import model.{Data, make}
import "core:format" as f
fn main() -> f.Error!void {
    mut scratch = [30]u8 { repeat 0 }
    let item = make()
    mut out = f.Writer { out: scratch[0..], used: 0 }
    try f.Describe.describe(item, mut out)
}
"""
            cache = ParseCache()
            entry.write_text(client)
            for enabled in (True, False, True):
                library.write_text(model + ("impl format.Describe for Data from fields\n" if enabled else ""))
                fresh = diagnostics(entry)
                reused = diagnostics(entry, cache)
                self.assertEqual([(e.code, e.message) for e in fresh], [(e.code, e.message) for e in reused])
                self.assertEqual([e.code for e in fresh], [] if enabled else ["E223"])
            library.write_text(model)
            entry.write_text(client + "impl f.Describe for Data from fields\n")
            errors = diagnostics(entry, cache)
            self.assertEqual([e.code for e in errors], ["E220"])
            self.assertIn("declared in this module", errors[0].message)
