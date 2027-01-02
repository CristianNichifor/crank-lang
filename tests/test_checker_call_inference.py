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

    def test_classify_once_per_argument_and_walk_once_per_shared_type(self):
        for call in ("take(n, n)", "take(n, 2)", "take(2, n)"):
            with self.subTest(call=call):
                checker, literals, walks = self.checked("fn take(comptime T: Type, a:T, b:T) {}", call)
                self.assertEqual((literals, walks), (48, 1))
                self.assertEqual(len(checker.inferred_calls), 24)

    def test_mentions_distinguish_cancelled_symbols_and_declaration_scopes(self):
        checker = frontend.Checker(frontend.Node("program", None))
        names = frozenset({"N"})
        plain = frontend.Ty("array", frontend.Ty("u8"), frontend.affine.Affine(1))
        cancelled = frontend.Ty("array", frontend.Ty("u8"), frontend.affine.Affine(1, (), names))
        self.assertEqual(plain, cancelled)
        self.assertEqual(checker._declared_mentions(plain, names), set())
        self.assertEqual(checker._declared_mentions(cancelled, names), names)
        self.assertEqual(checker._declared_mentions(cancelled, frozenset({"M"})), set())

    def test_reuse_preserves_per_call_bindings_and_conflict_locations(self):
        source = ("fn take(comptime T: Type, a:T, b:T) {} "
                  "fn put(comptime T: Type, a:mut T, b:T) {} "
                  "fn main() { mut i:i32=1 let j:u8=2 take(i,2) take(1,j) put(mut i,2) take(i,j) }")

        def check():
            program, _, checker, errors = frontend.compile_source(source)
            return program.dump(), checker.inferred_calls, [(d.code, d.token, d.message, d.hint, d.notes) for d in errors]

        with patch.object(frontend.Checker, "_declared_mentions", frontend.Checker.unbound_in):
            reference = check()
        actual = check()
        self.assertEqual(actual, reference)
        self.assertEqual([text for _, text in actual[1]], ["take(i32, ...)", "take(u8, ...)", "put(i32, ...)"])
        self.assertEqual([d[0] for d in actual[2]], ["E361"])

    def test_callback_rules_preserve_declaration_error_order(self):
        for ty, codes in (("Type", []), ("usize", ["E233"]), ("u8", ["E130"])):
            with self.subTest(ty=ty):
                source = f"fn apply(comptime T:{ty}, f:ref fn(i32)->i32) {{}}"
                _, _, _, errors = frontend.compile_source(source)
                self.assertEqual([d.code for d in errors], codes)

    def test_inferred_length_still_checks_the_constraint_at_the_call(self):
        source = ("fn take(comptime T: Type, comptime N: usize, a:[N]T) where N >= 2 {}\n"
                  "fn main() { let row = [1]i32 { 4 } take(row) }")
        _, _, _, errors = frontend.compile_source(source)
        self.assertEqual([d.code for d in errors], ["E182"])
        self.assertIn("N = 1", errors[0].message)
        self.assertIn("N >= 2", errors[0].hint)
        self.assertEqual(errors[0].token.line, 2)
