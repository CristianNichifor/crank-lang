"""Call checking only examines inference evidence when comptime arguments are omitted."""
import unittest
from unittest.mock import patch

from crank_lang.frontend import frontend


class CallInferenceTests(unittest.TestCase):
    def checked(self, declaration, call):
        source = declaration + "\nfn main() { let n = 7\n" + (call + "\n") * 24 + "}\n"
        with (patch.object(frontend, "_untyped_argument", wraps=frontend._untyped_argument) as literals,
              patch.object(frontend.affine, "constraints", wraps=frontend.affine.constraints) as constraints,
              patch.object(frontend.Checker, "unbound_in", autospec=True,
                           side_effect=frontend.Checker.unbound_in) as walks):
            _, _, checker, errors = frontend.compile_source(source)
        self.assertEqual(errors, [])
        constraints.assert_not_called()
        return checker, literals.call_count, walks.call_count

    def test_explicit_and_ordinary_calls_skip_inference(self):
        for declaration, call in (
            ("fn take(a:i32, b:i32) {}", "take(n, 2)"),
            ("fn take(comptime T: Type, a:T, b:T) {}", "take(i32, n, 2)"),
        ):
            with self.subTest(call=call):
                _, literals, walks = self.checked(declaration, call)
                self.assertEqual((literals, walks), (0, 0))

    def test_one_walk_per_argument_including_already_bound_parameters(self):
        checker, _, walks = self.checked("fn take(comptime T: Type, a:T, b:T) {}", "take(n, n)")
        self.assertEqual(walks, 48)
        self.assertEqual(len(checker.inferred_calls), 24)

    def test_inferred_length_still_checks_the_constraint_at_the_call(self):
        source = ("fn take(comptime T: Type, comptime N: usize, a:[N]T) where N >= 2 {}\n"
                  "fn main() { let row = [1]i32 { 4 } take(row) }")
        _, _, _, errors = frontend.compile_source(source)
        self.assertEqual([d.code for d in errors], ["E182"])
        self.assertIn("N = 1", errors[0].message)
        self.assertIn("N >= 2", errors[0].hint)
        self.assertEqual(errors[0].token.line, 2)
