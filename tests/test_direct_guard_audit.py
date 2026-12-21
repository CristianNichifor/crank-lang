"""Direct Wasm must reject unsupported bounds before omitting a runtime check."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.ir import bounds_facts, pass_verify
from crank_lang.ir.ir_verify import IRInvariantError
from tools.checks.conformance import checked


def program(body):
    source = f"""fn clamp(s: []u8, n: usize) -> usize {{
    if n < s.len {{ return n }}
    return s.len - 1
}}
fn probe(s: []u8, i: usize, j: usize) -> u8 {{
    while j > s.len {{ return 1 }}
    {body}
    return 0
}}
export extern "C" fn entry(i: usize, j: usize) -> u8 {{ return probe("abcdefgh", i, j) }}
"""
    with TemporaryDirectory() as folder:
        path = Path(folder, "probe.crk")
        path.write_text(source)
        return checked(path)


def strengthen(producer):
    def altered(*args, **kwargs):
        if producer.__name__ == "facts_after_statement" and args[0].kind != "if":
            return producer(*args, **kwargs)
        return {(view, key, slack + 1) if type(view) is int else (view, key, slack)
                for view, key, slack in producer(*args, **kwargs)}
    return altered


class DirectGuardAuditTests(unittest.TestCase):
    def test_stronger_than_enforcing_guard(self):
        for producer, source in (
            ("branch_facts", "if i < s.len { return s[i + 1] }"),
            ("branch_facts", "if i >= s.len { return 1 } else { return s[i + 1] }"),
            ("bound_facts", "while i < s.len { return s[i + 1] }"),
            ("bound_facts", "if i < s.len and s[i + 1] > 0 { return 1 }"),
            ("bound_facts", "if i >= s.len or s[i + 1] > 0 { return 1 }"),
            ("transitive_facts", "if j < s.len { if i <= j { return s[i + 1] } }"),
            ("facts_after_statement", "if i >= s.len or i == j { return 1 } if i != j { return s[i + 1] }"),
        ):
            with self.subTest(source=source):
                ir = program(source)
                with patch.object(memory, producer, strengthen(getattr(memory, producer))), \
                     pass_verify.verification("direct-wasm"), self.assertRaisesRegex(IRInvariantError, "bounds edge validation"):
                    DirectWasmBackend(ir).generate()

    def test_short_circuit_read_does_not_dominate_a_later_statement(self):
        ir = program("let ok = i == j and s[i] > 0\nif !ok { return s[i] }")
        with patch.object(memory, "sure_indexes", lambda n: {id(x) for x in pass_verify.nodes([n]) if x.kind == "index"}), \
             pass_verify.verification("direct-wasm"), self.assertRaisesRegex(IRInvariantError, "bounds read dominance"):
            DirectWasmBackend(ir).generate()

    def test_callee_cache_does_not_override_real_returns(self):
        for body in ("if i >= j { return s[clamp(s, i)] }",
                     "let at = clamp(s, i) if i >= j { return s[at] }"):
            with self.subTest(body=body):
                ir = program(body)
                ir.functions["clamp"].children[-1].children[0].children[1].value = 0
                with patch.object(bounds_facts, "result_below_parameters", return_value={0}), \
                     pass_verify.verification("direct-wasm"), self.assertRaisesRegex(IRInvariantError, "bounds call validation"):
                    DirectWasmBackend(ir).generate()

    def test_incorrect_length_alias(self):
        ir = program("let limit = s.len + 1 if i < limit { return s[i] }")

        def altered(node, views, aliases, taken):
            if node.kind == "bind" and views:
                return next(iter(views)), None

        with patch.object(memory, "guard_alias", altered), pass_verify.verification("direct-wasm"), \
             self.assertRaisesRegex(IRInvariantError, "bounds length alias"):
            DirectWasmBackend(ir).generate()

    def test_index_step_invalidates_saved_span(self):
        ir = program("mut k = i let span = s.len - k k += 1 if j < span { return s[k + j] }")
        with patch.object(memory, "retained_guard_aliases", lambda aliases, *_: aliases), \
             pass_verify.verification("direct-wasm"), self.assertRaisesRegex(IRInvariantError, "bounds fact retention"):
            DirectWasmBackend(ir).generate()

    def test_valid_guards_keep_identical_wasm(self):
        for body in ("if i < s.len and s[i] > 0 { return s[i] }",
                     "if i >= s.len or s[i] == 0 { return 1 }",
                     "let at = clamp(s, j) if i <= at { return s[i] }",
                     "if i > j { return s[clamp(s, i)] }",
                     "if j < s.len { if i < j { return s[i + 1] } }",
                     "while i < s.len { return s[i] }"):
            with self.subTest(body=body):
                ir = program(body)
                plain = DirectWasmBackend(ir).generate()[0]
                with pass_verify.verification("direct-wasm"):
                    self.assertEqual(DirectWasmBackend(ir).generate()[0], plain)
