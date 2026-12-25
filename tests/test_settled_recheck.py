"""A body that lowering left as it was is checked once, and a check leaves out library functions that nothing reaches."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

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
        whole, diagnostics, _ = _compile_path_owned(source)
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


if __name__ == "__main__": unittest.main()
