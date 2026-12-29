"""Fixture directives check concrete lowered functions on each backend."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.shared.wasm_binary import Module
from tools.checks.codegen_budgets import (BudgetError, check_fixture, declared_locals, main,
                                          parse_budgets, wasm_body_metrics)


BUDGETS = Path(__file__).parent / "fixtures" / "codegen-budgets"
FIXTURE = BUDGETS / "lookup.crk"
GENERIC = """
fn lookup(comptime N: usize, items: [N]u8, index: usize) -> u8 {
    return items[index]
}

export extern "C" fn probe(index: usize) -> u8 {
    return lookup([1]u8 { 7 }, index)
}
"""


class CodegenBudgetTests(unittest.TestCase):
    def fixture(self, source):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "main.crk"
        path.write_bytes(source.encode("utf-8"))
        return path

    def cli(self, path):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            status = main([str(path)])
        return status, output.getvalue(), error.getvalue()

    def test_all_codegen_budget_fixtures(self):
        fixtures = sorted(BUDGETS.glob("*.crk"))
        self.assertTrue(fixtures, f"No budget fixtures found in {BUDGETS}")
        for path in fixtures:
            with self.subTest(fixture=path.name):
                rows = check_fixture(path)
                self.assertTrue(rows, "No budget measurements")
                for row in rows:
                    self.assertTrue(row["passed"],
                                    f"{path}:{row['line']}: {row['backend']} {row['specialization']} "
                                    f"{row['metric']}{row['comparison']}{row['limit']}, got {row['actual']}")

    def test_list_discovers_the_ci_inventory_without_compilation_or_execution(self):
        output = io.StringIO()
        with redirect_stdout(output), patch("tools.checks.codegen_budgets.compile_path") as compile_path, \
                patch("tools.checks.codegen_budgets.allocation_counts") as run:
            self.assertEqual(main(["--list"]), 0)
            compile_path.assert_not_called()
            run.assert_not_called()
        rows = json.loads(output.getvalue())
        expected = [(path.name, budget.line) for path in sorted(BUDGETS.glob("*.crk"))
                    for budget in parse_budgets(path.read_text(encoding="utf-8"))]
        self.assertEqual([(Path(r["fixture"]).name, r["line"]) for r in rows], expected)
        self.assertTrue(all("actual" not in row and "passed" not in row for row in rows))

    def test_list_identifies_bad_directive_without_printing_partial_inventory(self):
        path = self.fixture("\n// codegen: native function=main bounds<0")
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            self.assertEqual(main(["--list", str(FIXTURE), str(path)]), 2)
        self.assertEqual(output.getvalue(), "")
        self.assertIn(f"{path}: line 2: malformed", error.getvalue())

    def test_no_implicit_execution(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ended:
            main([])
        self.assertEqual(ended.exception.code, 2)

    def test_fixture_without_assertions_is_an_error(self):
        status, output, error = self.cli(self.fixture("fn main() {}"))
        self.assertEqual((status, output), (2, ""))
        self.assertIn("no codegen budgets", error)

    def test_passing_fixture_records_exact_metrics_targets_and_profile(self):
        status, output, error = self.cli(FIXTURE)
        self.assertEqual((status, error), (0, ""))
        rows = json.loads(output)
        self.assertEqual([(r["backend"], r["target"], r["function"], r["metric"], r["actual"]) for r in rows], [
            ("native", "native", "lookup", "bounds", 0),
            ("native", "native", "unchecked_lookup", "bounds", 1),
            ("native", "native", "unchecked_range", "bounds", 1),
            ("native", "native", "counted_range", "bounds", 1),
            ("direct-wasm", "wasm", "lookup", "locals", 0),
        ])
        self.assertTrue(all(r["passed"] and r["profile"] == "hosted" for r in rows))

    def test_failed_budgets_report_counts_and_return_one(self):
        source = FIXTURE.read_text().replace("bounds==1", "bounds==0").replace("locals<=4", "locals==1")
        status, output, error = self.cli(self.fixture(source))
        self.assertEqual((status, error), (1, ""))
        rows = json.loads(output)
        self.assertEqual([r["passed"] for r in rows], [True, False, False, False, False])
        self.assertEqual([r["actual"] for r in rows], [0, 1, 1, 1, 0])

    def test_call_result_proof_and_independent_slice_control(self):
        path = FIXTURE.with_name("call-proof.crk")
        rows = check_fixture(path)
        self.assertEqual([(r["function"], r["metric"]) for r in rows], [
            ("clamped", "bounds"), ("independent", "bounds"),
            ("clamped", "locals"), ("clamped", "body_bytes"), ("independent", "body_bytes"),
        ])
        self.assertTrue(all(r["passed"] for r in rows), rows)
        # Replacing the return proof must restore a native check. A body
        # budget cannot be satisfied by the local count for that same slot.
        source = path.read_text().replace("return items.len - 1", "return index")
        source = re.sub(r"body_bytes<=[0-9]+", "body_bytes<=1", source)
        status, output, error = self.cli(self.fixture(source))
        self.assertEqual((status, error), (1, ""))
        rows = json.loads(output)
        self.assertEqual([r["actual"] for r in rows[:2]], [1, 1])
        self.assertEqual([r["passed"] for r in rows], [False, True, True, False, False])

    def test_body_bytes_exclude_imports_and_multibyte_size_prefix(self):
        module = Module()
        module.import_function("test", "imported", (), None)
        first = module.declare_function(("i32",), None)
        module.define_function(first, (), b"\x01" * 128)
        second = module.declare_function((), None)
        module.define_function(second, ("i32", "i32"), b"")
        # Local group vector, instructions and end opcode.
        self.assertEqual(wasm_body_metrics(module.encode()), {
            first: {"locals": 0, "body_bytes": 130},
            second: {"locals": 2, "body_bytes": 4},
        })

    def test_strict_directive_validation(self):
        examples = {
            "// codegen: wasm function=f locals<=4": "unknown backend",
            "// codegen: native function=f locals<=4": "unsupported metric",
            "// codegen: direct-wasm function=f bounds<=4": "unsupported metric",
            "// codegen: native function=f bounds<4": "malformed",
            "// codegen: native function=f bounds==-1": "malformed",
            "// codegen: native function=f bounds==1 // extra": "malformed",
            "// codegen native function=f bounds==1": "malformed",
            "// codegen: native function=f bounds==1\n// codegen: native function=f bounds<=3": "duplicate",
            'fn main() { print("// codegen: native function=f bounds==1") }': "no codegen budgets",
        }
        for source, reason in examples.items():
            with self.subTest(source=source), self.assertRaisesRegex(BudgetError, reason):
                parse_budgets(source)

    def test_crlf_and_tabs(self):
        source = FIXTURE.read_text().replace("\n", "\r\n").replace("// codegen: ", "\t// codegen:\t")
        self.assertEqual(check_fixture(self.fixture(source)), check_fixture(FIXTURE))

    def test_missing_and_ambiguously_specialized_functions_error(self):
        with self.assertRaisesRegex(BudgetError, r"missing has 0 specializations"):
            check_fixture(self.fixture(FIXTURE.read_text().replace("function=lookup", "function=missing")))
        directive = "// codegen: native function=lookup bounds==1\n"
        rows = check_fixture(self.fixture(directive + GENERIC))
        self.assertTrue(rows[0]["passed"])
        self.assertRegex(rows[0]["specialization"], r"^lookup__ct_[0-9]+$")
        multiple = GENERIC.replace("return lookup([1]u8 { 7 }, index)",
                                   "return lookup([1]u8 { 7 }, index) + lookup([2]u8 { 7, 8 }, index)")
        with self.assertRaisesRegex(BudgetError, r"lookup has 2 specializations"):
            check_fixture(self.fixture(directive + multiple))

    def test_omitted_direct_wasm_body_is_a_metric_error(self):
        path = self.fixture("""// codegen: direct-wasm function=helper locals<=4
fn helper(a: i32) -> i32 { return a }
export extern "C" fn probe(a: i32) -> i32 { return helper(a) }
""")
        status, output, error = self.cli(path)
        self.assertEqual((status, output), (2, ""))
        self.assertIn("no locals metric for emitted function helper", error)

    def test_unavailable_requested_backend_does_not_skip_the_budget(self):
        with patch("tools.checks.codegen_budgets.DirectWasmBackend",
                   side_effect=NotImplementedError("backend unavailable")):
            status, output, error = self.cli(FIXTURE)
        self.assertEqual((status, output), (2, ""))
        self.assertIn("direct-wasm (hosted, wasm): backend unavailable", error)

    def test_wasm_local_groups_count_slots_and_skip_imported_functions(self):
        module = Module()
        module.import_function("test", "imported", ("i32",), None)
        first = module.declare_function(("i32", "i64"), None)
        module.define_function(first, ("i32", "i32", "i64", "i32"), b"")
        second = module.declare_function(("i32",), None)
        module.define_function(second, (), b"")
        self.assertEqual(declared_locals(module.encode()), {first: 4, second: 0})

    def test_invalid_wasm_artifact_never_publishes_partial_metrics(self):
        # One function with no locals. Corrupt only the sections used to
        # attribute a final body's local declarations to its function slot.
        header = b"\0asm\x01\0\0\0"
        functions = b"\x03\x02\x01\x00"
        code = b"\x0a\x04\x01\x02\x00\x0b"
        cases = [
            (functions + code + code, "duplicate"),
            (functions + b"\x0a\x01\x00", "disagree"),
            (functions + b"\x0a\x03\x01\x01\x00", "incomplete"),
            (functions + b"\x0a\x06\x01\x04\x01\x01\xff\x0b", "local type"),
            (functions + b"\x0a\x05\x01\x02\x00\x0b\x00", "trailing bytes"),
        ]
        for payload, reason in cases:
            with self.subTest(reason=reason), patch(
                    "tools.checks.codegen_budgets.DirectWasmBackend.generate",
                    return_value=(header + payload, None)):
                status, output, error = self.cli(FIXTURE)
                self.assertEqual((status, output), (2, ""))
                self.assertIn("direct-wasm (hosted, wasm)", error)
                self.assertIn(reason, error)

    def test_vector_locals_count_as_single_slots(self):
        module = Module()
        fn = module.declare_function((), None)
        module.define_function(fn, ("v128", "i32", "v128"), b"")
        self.assertEqual(declared_locals(module.encode()), {fn: 3})

    def test_missing_native_counts_cannot_satisfy_zero_budget(self):
        with patch("tools.checks.codegen_budgets.NativeBounds.generate", return_value=("", None)):
            status, output, error = self.cli(FIXTURE)
        self.assertEqual((status, output), (2, ""))
        self.assertIn("no bounds metric for emitted function lookup", error)

    def test_unrepresentable_limit_is_a_directive_error(self):
        with patch("tools.checks.codegen_budgets.int", side_effect=ValueError("digit limit")):
            with self.assertRaisesRegex(BudgetError, "line 1: invalid codegen limit"):
                parse_budgets("// codegen: native function=f bounds==1")
