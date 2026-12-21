"""Compare the proposed clauses with guards on bundled APIs."""

from pathlib import Path
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
from crank_lang.frontend.frontend import core_module_path, lex
from crank_lang.frontend.traits import source_name
from test_native_bounds_facts import function_bodies
from tools.checks.conformance import checked


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "contract-api-comparison.crk"


def token_count(text):
    tokens, errors = lex(text)
    if errors:
        raise AssertionError(errors)
    return sum(token.kind not in {"space", "nl", "comment", "eof"} for token in tokens)


class ContractApiComparisonTests(unittest.TestCase):
    def test_candidate_clauses_save_no_tokens_on_enforced_entry_checks(self):
        comparisons = (
            ("core/float.crk", "assert(left.len == right.len)", "requires { left.len == right.len }", 10),
            ("core/views.crk", "assert(size > 0)", "requires { size > 0 }", 6),
        )
        for path, current, proposed, count in comparisons:
            with self.subTest(path=path):
                self.assertIn(current, (ROOT / path).read_text(encoding="utf-8"))
                self.assertEqual(token_count(current), count)
                self.assertEqual(token_count(proposed), count)

    def test_typed_no_room_guard_proves_real_endpoint_output_loop(self):
        ir = checked(FIXTURE)
        finish = next(name for name, function in ir.functions.items()
                      if core_module_path(function.token) == "net_address" and source_name(name) == "finish")
        emitted, _ = CBackend(ir).generate()
        body = function_bodies(emitted, ("core_net_address_finish",))["core_net_address_finish"]
        self.assertIn("UNI_FAILURE_PATH()", body)
        self.assertIn("(arg_out).data[", body)
        self.assertNotIn("uni_index(", body)
        checks = []
        index_trap = MemoryEmitter.index_trap

        def observe(emitter, node):
            if emitter.fn.value == finish:
                checks.append(node)
            return index_trap(emitter, node)

        with patch.object(MemoryEmitter, "index_trap", observe):
            wasm = DirectWasmBackend(ir)
            self.assertIn(finish, wasm.ir.functions)
            wasm.generate()
        self.assertEqual(checks, [])
