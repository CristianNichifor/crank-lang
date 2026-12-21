"""A field-derived generic ordering is checked before, and emitted only on, use."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import ParseCache, compile_path
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import lower


ROOT = Path(__file__).resolve().parent


class DerivedGenericOrderTests(unittest.TestCase):
    def test_bounds_and_sites(self):
        for case, code, message, line in (
            ("field", "E223", "Field key of Row has type K", 3),
            ("equal", "E229", "bound L: Equal", 7),
            ("use", "E223", "str does not implement Ordered", 10),
            ("enum", "E229", "requires an impl of Equal", 4),
            ("shadow", "E229", "requires an impl of Equal", 8),
            ("local", "E220", "Ordered from core:sort", 7),
        ):
            with self.subTest(case=case):
                path = ROOT / "reject" / f"traits-derived-generic-order-{case}.crk"
                try:
                    _, _, errors, _ = compile_path(path)
                except Fault as fault:
                    errors = [fault.diagnostic]
                self.assertEqual(len(errors), 1, errors)
                self.assertEqual(errors[0].code, code)
                self.assertIn(message, errors[0].message)
                self.assertEqual(errors[0].token.line, line)

    def test_only_used_applications_emit_methods(self):
        path = ROOT / "pass" / "traits-derived-generic-order.crk"
        _, checker, errors, _ = compile_path(path)
        self.assertFalse(errors)
        checker.include_tests = False
        ir = lower(checker)
        names = [name for name in ir.functions if "__Ordered__Row__less" in name]
        self.assertEqual(len(names), 2, names)
        self.assertFalse(any("__Ordered__Pair__less" in name for name in ir.functions))
        output = []
        Interpreter(ir, output.append).run()
        self.assertEqual(output, ["true false true"])

    def test_changed_imported_bounds_are_checked_again(self):
        source = (ROOT / "pass" / "support" / "derived_generic_order.crk").read_text()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text((ROOT / "pass" / "traits-derived-generic-order.crk").read_text())
            library = path.parent / "support" / "derived_generic_order.crk"
            library.parent.mkdir()
            library.write_text(source)
            cache = ParseCache()
            self.assertFalse(compile_path(path, parse_cache=cache)[2])
            library.write_text(source.replace("where K: ordering.Ordered", "where K: Equal"))
            errors = compile_path(path, parse_cache=cache)[2]
            fresh = compile_path(path)[2]
            self.assertEqual([(e.code, e.message) for e in errors], [(e.code, e.message) for e in fresh])
            self.assertTrue(any(e.code == "E223" and "Field key of Row" in e.message for e in errors), errors)
