"""Call edges reused within a single lowering agree with fresh tree walks."""
from pathlib import Path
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


class NoRegistrations(dict):
    def __setitem__(self, key, value):
        pass


class RuntimeEdges(unittest.TestCase):
    WITH_VIEWS = SOURCE + """
fn tail(bytes: []u8, n: usize) -> []u8 {
    if n == 0 { return bytes }
    return tail(bytes[1..], n - 1)
}
fn slice_at(bytes: []u8) -> []u8 { return tail(bytes, 1) }
fn storage(space: mut Arena) -> i32 { return base(7) }
"""

    def test_fresh_calls_use_registered_functions_without_respecializing(self):
        from crank_lang.ir.ir import Lowerer

        specialize = Lowerer.specialize
        requests = []

        def observed(lowerer, name, mapping, site=None):
            if site is not None: requests.append((name, bool(mapping)))
            return specialize(lowerer, name, mapping, site)

        with patch.object(Lowerer, "specialize", observed):
            # Force every operand list through the general argument splitter.
            general = Lowerer(checked(self.WITH_VIEWS))
            general._direct_arities = NoRegistrations()
            checker = general.checker
            with patch.object(checker, "call_parts", wraps=checker.call_parts) as split:
                expected = general.lower()
            self.assertEqual(split.call_count, 13)
            self.assertEqual(len(requests), 11)
            self.assertEqual(requests.count(("base", False)), 4)
            self.assertIn(("tail", False), requests)  # recursive call
            for lowering, observer in ((lower, None), (_lower_owned_fresh, None),
                                       (_lower_owned_fresh, lambda *args: None)):
                with self.subTest(lowering=lowering, observed=bool(observer)):
                    requests.clear()
                    checker = checked(self.WITH_VIEWS)
                    with patch.object(checker, "call_parts", wraps=checker.call_parts) as split:
                        actual = lowering(checker, _observe=observer)
                    self.assertEqual(requests, [("identity", True)])
                    # Indirect call, generic instantiation and print intrinsic.
                    self.assertEqual(split.call_count, 3)
                    self.assertEqual(actual.dump(), expected.dump())

    def test_view_result_and_argument_loan_share_the_projection(self):
        from crank_lang.semantics.origins import Origins

        places, seen = Origins.places, []
        def observed(analysis, node, roots):
            if analysis.function.value == "slice_at": seen.append(node.value)
            return places(analysis, node, roots)

        with patch.object(Origins, "places", observed):
            program = lower(checked(self.WITH_VIEWS))
        # tail borrows only bytes. Its scalar offset needs no fields, and
        # the same projection of bytes supplies both the loan and result.
        self.assertEqual(seen, ["bytes"])
        for function in ("tail", "slice_at"):
            self.assertEqual(program.functions[function].attrs["return_origins"], [0])

    def test_module_summaries_use_the_same_edges_as_independent_walks(self):
        from crank_lang.semantics.arena_provenance import ArenaProvenance
        from crank_lang.semantics.origins import Origins

        expected = lower(checked(self.WITH_VIEWS))
        arena_walk, origin_walk = ArenaProvenance.callees, Origins.summary_callees
        observed = []

        def observe(ir, arena, brands):
            self.assertIsNotNone(arena)
            calls = ir._summary_callees
            observed.append(calls)
            self.assertEqual(calls.keys(), ir.functions.keys())
            for name, function in ir.functions.items():
                self.assertEqual(calls[name], arena_walk(arena, function), name)
            origins = Origins(ir)
            for name in origins.summaries:
                self.assertEqual(calls[name] & origins.summaries.keys(),
                                 origin_walk(origins, ir.functions[name]), name)
            self.assertEqual(calls["tail"], {"tail"})
            self.assertEqual(calls["slice_at"], {"tail"})
            self.assertEqual(calls["apply"], {"base"})

        with patch.object(ArenaProvenance, "callees", side_effect=AssertionError("arena walk")), \
                patch.object(Origins, "summary_callees", side_effect=AssertionError("origin walk")):
            actual = _lower_owned_fresh(checked(self.WITH_VIEWS), _observe=observe)
        self.assertEqual(len(observed), 1)
        self.assertFalse(hasattr(actual, "_summary_callees"))
        self.assertEqual(actual.dump(), expected.dump())

    def test_nested_deferred_task_closure_and_foreign_calls(self):
        from crank_lang.frontend.modules import ModuleLoader
        from crank_lang.semantics.arena_provenance import ArenaProvenance
        from crank_lang.semantics.origins import Origins

        def observe(ir, arena, brands):
            runtime = arena or ArenaProvenance(ir)
            origins = Origins(ir)
            self.assertTrue(any(ir._summary_callees.values()))
            for name, calls in ir._summary_callees.items():
                function = ir.functions[name]
                self.assertEqual(calls, runtime.callees(function), name)
                self.assertEqual(calls & origins.summaries.keys(), origins.summary_callees(function), name)

        for fixture in ("pass/defer-owner.crk", "pass/task-closure-scalar-ref.crk",
                        "pass/task-nested.crk", "native-c-interop/cleanup.crk"):
            with self.subTest(fixture=fixture):
                path = Path(__file__).resolve().parent / fixture
                _, checker, diagnostics = ModuleLoader().load(path)[:3]
                self.assertFalse(diagnostics)
                _lower_owned_fresh(checker, _observe=observe)

    def test_unobserved_lowering_never_scans_the_operand_list_for_calls(self):
        from crank_lang.semantics.liveness import Bindings
        with patch.object(Bindings, "_collect_calls", side_effect=AssertionError("unexpected call capture")):
            lower(checked(self.WITH_VIEWS))

    def test_audit_and_failed_observer_never_retain_transient_edges(self):
        with pass_verify.verification("native"):
            lower(checked(SOURCE), _observe=lambda ir, *_: self.assertFalse(hasattr(ir, "_summary_callees")))
        seen = []

        def interrupted(ir, *_):
            seen.append(ir)
            self.assertTrue(ir._summary_callees)
            raise RuntimeError("interrupted")

        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            lower(checked(SOURCE), _observe=interrupted)
        self.assertFalse(hasattr(seen[0], "_summary_callees"))
        self.assertFalse(hasattr(seen[0], "_summary_default_allocation"))

    def test_collect_only_runtime_operands_and_decline_unwalked_scopes(self):
        from types import SimpleNamespace
        from crank_lang.frontend.frontend import Node
        from crank_lang.semantics.liveness import Bindings

        def call(name, *args, **attrs):
            return Node("call", None, None, [Node("name", None, name), *args], attrs)

        def function(name, statement):
            return Node("fn", None, name, [statement], {"params": []})

        functions = {
            "first": function("first", Node("return", None, children=[
                call("buffer", call("second"), call("third", call("first"), indirect=True),
                     fields={"value": call("last")})])),
            "second": function("second", call("first")),
            "third": function("third", Node("return", None, children=[call("first", body=[call("second")])])),
            "last": function("last", Node("return", None)),
        }
        ir = SimpleNamespace(functions=functions, _summary_callees={})
        bindings = Bindings(ir)
        bindings.collected = {}
        bindings.run()
        # The type operand and indirect call do not contribute direct edges.
        # A statement call and a nested block both need a fresh walk.
        self.assertEqual(ir._summary_callees, {"first": {"first", "last"}, "last": set()})
