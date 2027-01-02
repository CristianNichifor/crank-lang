"""Declared functions bypass intrinsic classification after call resolution."""
import unittest
from unittest.mock import patch

from crank_lang.frontend import frontend
from crank_lang.frontend.frontend import Checker, compile_source


def checked(source):
    program, _, _, diagnostics = compile_source(source)
    return program.dump(), [(d.code, d.token.start, d.message, d.hint) for d in diagnostics]


class DeclaredCallTests(unittest.TestCase):
    def test_exact_scalar_calls_skip_intrinsic_and_inference_work(self):
        calls = " ".join(f"let v{i} = inc(x)" for i in range(32))
        source = f"fn inc(x: u8) -> u8 {{ return x + 1 }} fn many(x: u8) {{ {calls} }}"
        with (patch.object(frontend, "KEY_POLICY_INTRINSICS") as policies,
              patch.object(Checker, "substitute", side_effect=AssertionError("scalar substitution")),
              patch.object(Checker, "fallible_expected", side_effect=AssertionError("result inference"))):
            self.assertEqual(checked(source)[1], [])
            policies.__contains__.assert_not_called()

    def test_declared_calls_match_full_dispatch(self):
        prefix = "fn first(x: u8) -> u8 { return x } fn main() { "
        for statement, code in (
            ("print(first(first(42)))", None),
            ("print(first(256))", "E103"),
            ("print(first())", "E108"),
            ("print(first(true))", "E103"),
            ("print(first(1, 2))", "E108"),
            ("mut x: u8 = 0 print(first(mut x))", "E111"),
        ):
            with self.subTest(statement=statement):
                source = prefix + statement + " }"
                with patch.object(frontend, "BUILTINS", {*frontend.BUILTINS, "first"}):
                    reference = checked(source)
                actual = checked(source)
                self.assertEqual(actual, reference)
                self.assertEqual([d[0] for d in actual[1]], [code] if code else [])

    def test_concrete_generic_parameters_and_return_still_substitute(self):
        source = "fn keep(comptime T: Type, x: T) -> T { return x } fn run(x: u8) -> u8 { return keep(u8, x) }"
        calls = []
        substitute = Checker.substitute

        def observe(checker, ty, mapping):
            if ty.name == "T" and mapping:
                calls.append(mapping["T"].name)
            return substitute(checker, ty, mapping)

        with patch.object(Checker, "substitute", observe):
            self.assertEqual(checked(source)[1], [])
        self.assertEqual(calls, ["u8", "u8"])

    def test_only_live_mutable_iterations_need_member_paths(self):
        source = """type Pair { left: [2]i32, right: [2]i32 }
fn add(p: mut Pair) {
    let count = p.right.len
    for mut item in p.left { item += p.right[0] }
    let last = p.left[1]
}"""
        original, visited = Checker.mark_disjoint_iteration_access, []

        def observe(checker, member):
            visited.append(member.value)
            return original(checker, member)

        with patch.object(Checker, "mark_disjoint_iteration_access", observe):
            self.assertEqual(checked(source)[1], [])
        self.assertEqual(visited, ["right"])
        self.assertEqual([d[0] for d in checked(source.replace("p.right[0]", "p.left[0]"))[1]], ["E112"])
