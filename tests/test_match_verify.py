"""Inject faults between checked enum matches and ownership analysis."""
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import compile_source
from crank_lang.ir import enum_lowering
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import nodes, verification


class MatchVerificationTests(unittest.TestCase):
    source = """
        enum E { Left(i32), Right(i32) }
        fn choose(e: E) -> i32 {
            match e {
                E.Left(x) { return x }
                E.Right(y) { return y }
            }
        }
    """

    def check(self, mutate=None, source=None):
        _, _, checker, diagnostics = compile_source(source or self.source)
        self.assertEqual(diagnostics, [])
        original = enum_lowering.lower_matches

        def transform(ir, checker):
            original(ir, checker)
            if mutate:
                body = ir.functions["choose"].children[0].attrs["body"]
                branch = body[1]
                first = branch.attrs["body"][0].children[0]
                last = branch.attrs["else"][0].children[0]
                mutate(body, branch.children[0], first, last)

        with verification("direct-wasm"), patch.object(enum_lowering, "lower_matches", transform):
            lower(checker)

    def test_valid(self):
        self.check()
        self.check(source="""
            enum Kind { Whole { low: i32, high: i32 }, Other }
            fn describe(k: Kind) -> i32 {
                match borrow k {
                    Kind.Whole { low: _, high: _ } { return 1 }
                    Kind.Other { return 0 }
                }
            }
        """)
        self.check(source=self.source.replace("match e", "match borrow e"))
        self.check(source=self.source.replace("E.Right(y) { return y }", "_ { return 0 }"))

    def test_only_consuming_affine_nested_matches_move(self):
        for ty, mode, action in [("i32", "", "name"), ("Buffer(u8)", "borrow ", "name"),
                                 ("Buffer(u8)", "move ", "move")]:
            with self.subTest(payload=ty, mode=mode):
                source = f"""
                    enum Leaf(comptime T: Type) {{ Value(T), Empty }}
                    enum Page {{ Entry(Leaf({ty})) }}
                    fn choose(p: Page) {{
                        match {mode}p {{
                            Page.Entry(Leaf.Value(_)) {{}}
                            Page.Entry(Leaf.Empty) {{}}
                        }}
                    }}
                """
                _, _, checker, diagnostics = compile_source(source)
                self.assertEqual(diagnostics, [])
                with verification("direct-wasm"):
                    ir = lower(checker)
                _, inner = [n for n in nodes(ir.functions["choose"].children)
                                if n.attrs.get("match_scrutinee")]
                value = inner.children[0]
                self.assertEqual(value.kind, "prefix" if action == "move" else "name")
                if action == "move":
                    self.assertEqual(value.value, "move")
                self.assertEqual(bool(inner.attrs.get("borrow_alias")), mode == "borrow ")

    def test_forged_evidence(self):
        def duplicate(body, test, first, last):
            body.append(body[1].attrs["body"][0])

        for label, mutate in [
            ("swapped branch", lambda b, t, f, l: t.attrs.update(tag=2)),
            ("wrong scrutinee", lambda b, t, f, l: setattr(t.children[0], "value", "e")),
            ("same type, different tag", lambda b, t, f, l: f.attrs.update(tag=2)),
            ("unproved last arm", lambda b, t, f, l: l.attrs.update(tag_known="tested")),
            ("borrow instead of take", lambda b, t, f, l: setattr(l, "kind", "enum_borrow")),
            ("duplicated payload", duplicate),
            ("deleted match", lambda b, t, f, l: b.clear()),
        ]:
            with self.subTest(label=label), self.assertRaises(IRInvariantError) as caught:
                self.check(mutate)
            self.assertIn("enum match lowering [direct-wasm], function choose", caught.exception.diagnostic.message)
