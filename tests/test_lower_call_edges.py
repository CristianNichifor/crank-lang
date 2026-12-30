"""Call edges reused within a single lowering agree with fresh tree walks."""
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.ir import pass_verify
from crank_lang.ir.ir import lower, _lower_owned_fresh
from crank_lang.semantics import self_recursion

SOURCE = """
type Answer { value: i32 }
fn identity(comptime T: Type, x: T) -> T { return x }
fn choose(n: i32) -> i32 {
    if n > 1 { return again(n - 1) }
    return base(n)
}
fn again(n: i32) -> i32 { return choose(n) }
fn base(n: i32) -> i32 { return n }
fn apply(f: fn(i32) -> i32, n: i32) -> i32 { return f(base(n)) }
fn main() {
    let result = Answer { value: identity(i32, choose(base(3))) }
    print(apply(base, result.value))
}
"""


def checked(source):
    _, _, checker, diagnostics = compile_source(source)
    assert not diagnostics, diagnostics
    return checker


class RecursionEdges(unittest.TestCase):
    def test_only_settled_bodies_skip_the_second_walk(self):
        original = self_recursion.mutual_recursion
        calls, walked = {}, []

        def observe(functions, *, settled_calls):
            for name, edges in settled_calls.items():
                self.assertEqual(edges, self_recursion._callees(functions[name], functions) - {name})
                calls[name] = edges
            with patch.object(self_recursion, "_callees", wraps=self_recursion._callees) as visit:
                result = original(functions, settled_calls=settled_calls)
                walked.extend(call.args[0].value for call in visit.call_args_list)
            return result

        for lowering in (lower, _lower_owned_fresh):
            calls.clear()
            walked.clear()
            with patch.object(self_recursion, "mutual_recursion", observe):
                actual = lowering(checked(SOURCE))
            self.assertEqual(calls["choose"], {"again", "base"})
            self.assertEqual(calls["again"], {"choose"})
            self.assertEqual(calls["base"], set())
            instance, = [name for name in actual.functions if name.startswith("identity__ct_")]
            self.assertEqual(calls["main"], {instance, "choose", "base", "apply"})
            self.assertEqual(calls["apply"], {"base"})
            self.assertEqual(walked, [instance])
            with patch.object(self_recursion, "mutual_recursion", lambda f, **kw: original(f)):
                self.assertEqual(actual.dump(), lowering(checked(SOURCE)).dump())

    def test_cycle_diagnostic_and_audit_fallback(self):
        source = SOURCE.replace("return base(n)", "return again(n)")
        def diagnostic():
            with self.assertRaises(Fault) as caught:
                lower(checked(source))
            found = caught.exception.diagnostic
            self.assertEqual(found.code, "E712")
            return found.message, found.token, found.hint
        ordinary = diagnostic()
        with pass_verify.verification("native"), patch.object(
                self_recursion, "_callees", wraps=self_recursion._callees) as walk:
            self.assertEqual(diagnostic(), ordinary)
            self.assertIn("choose", [call.args[0].value for call in walk.call_args_list])
