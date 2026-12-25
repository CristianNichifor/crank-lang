"""A body that lowering left as it was is checked once, and checks and builds leave out library functions that nothing reaches."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import FLOAT_FORMATTER_MODULE, build
from crank_lang.frontend.frontend import Checker
from crank_lang.frontend.modules import _compile_path_owned
from crank_lang.ir.ir import _lower_owned_with_native_evidence

ROOT = Path(__file__).resolve().parents[1]
PASS = ROOT / "tests" / "pass"


class SettledRecheckTests(unittest.TestCase):
    def c_of(self, source, *flags):
        with tempfile.TemporaryDirectory() as folder:
            run = subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(source), "--emit", "c", *flags, "-o", folder],
                                 capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(run.returncode, 0, run.stderr)
            return (Path(folder) / "module.c").read_text(encoding="utf-8")

    def test_the_audit_that_checks_every_body_again_gives_the_same_c(self):
        # int.max_value becomes a literal, error_message another call, and a fn value keeps its type.
        for source in (PASS / "int-truncate.crk", ROOT / "examples" / "function-values.crk", ROOT / "examples" / "error-context.crk"):
            with self.subTest(source=source.name):
                self.assertEqual(self.c_of(source), self.c_of(source, "--verify-ir"))

    def test_a_check_reads_the_library_functions_that_the_program_reaches(self):
        source = PASS / "key-policy-qualified.crk"
        whole, diagnostics, _ = _compile_path_owned(source, reached_only=False)
        self.assertEqual((diagnostics, whole.unreached), ([], {}))
        reached, diagnostics, _ = _compile_path_owned(source, reached_only=True)
        self.assertEqual(diagnostics, [])
        self.assertEqual(list(reached.functions), list(whole.functions))
        self.assertTrue(reached.unreached)
        self.assertTrue(all(fn.attrs["core_module"] for fn in reached.unreached.values()))
        policy = next(n for n in reached.records.values() if "key_policy_hash" in n.attrs)
        self.assertTrue({policy.attrs["key_policy_hash"], policy.attrs["key_policy_equal"]} <= reached.checked_bodies)
        names, original = set(), Checker.block

        def block(checker, body, *args, **options):
            names.add(checker.current.value)
            return original(checker, body, *args, **options)
        Checker.block = block
        try: _lower_owned_with_native_evidence(reached)
        finally: Checker.block = original
        self.assertTrue(names.isdisjoint(reached.unreached))

    def wasm_of(self, source, **options):
        def checked(implicit_modules=()):
            checker, diagnostics, _ = _compile_path_owned(source, implicit_modules, target="wasm", **options)
            self.assertEqual(diagnostics, [])
            checker.include_tests = False
            return checker
        with tempfile.TemporaryDirectory() as folder:
            build(checked(), folder, _owned_lowering=True, wasi=True, recompile=checked)
            return (Path(folder) / "module.wasm").read_bytes()

    def test_a_build_without_the_unreached_functions_writes_the_same_module(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "main.crk"
            # The float makes the backend compile in core:format_float, which no source names.
            source.write_text('import "core:utf8" as utf8\nimport "core:map" as map\nfn main() { print(0.1) }\n')
            self.assertEqual(self.wasm_of(source), self.wasm_of(source, reached_only=False))

    def test_what_a_backend_calls_itself_is_never_left_out(self):
        checker, diagnostics, _ = _compile_path_owned(PASS / "key-policy-qualified.crk", (FLOAT_FORMATTER_MODULE,), target="wasm")
        self.assertEqual(diagnostics, [])
        entries = set(checker.implicit_symbols[FLOAT_FORMATTER_MODULE].values()) & checker.functions.keys()
        self.assertTrue(entries)
        self.assertTrue(entries.isdisjoint(checker.unreached))

    def test_lowering_refuses_a_call_to_a_function_that_was_left_out(self):
        checker, diagnostics, _ = _compile_path_owned(PASS / "key-policy-qualified.crk")
        self.assertEqual(diagnostics, [])
        policy = next(n for n in checker.records.values() if "key_policy_hash" in n.attrs)
        name = policy.attrs["key_policy_hash"]
        checker.unreached[name] = checker.functions[name]
        with self.assertRaisesRegex(RuntimeError, "was left out of the check"): _lower_owned_with_native_evidence(checker)


if __name__ == "__main__": unittest.main()
