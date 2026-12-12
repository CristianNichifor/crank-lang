"""Producer-bound, one-shot lowering through the recording module loader."""
import inspect
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault
from crank_lang.incremental.incremental_functions import _Transaction
from crank_lang.ir.ir import lower
from crank_lang.incremental.semantic_dependencies import _RecordingLoader, capture_manifest


class OwnedProducerTests(unittest.TestCase):
    def write_source(self, directory, source):
        path = Path(directory) / "main.crk"
        path.write_text(source)
        return path

    def test_loader_checks_and_consumes_only_its_discovered_program(self):
        source = """
            fn main()->i32 { return helper(7) }
            fn helper(value:i32)->i32 { return value+1 }
        """
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_source(directory, source)

            expected_loader = _RecordingLoader()
            _, expected_checker, diagnostics, _ = expected_loader.load(path)
            self.assertEqual(diagnostics, [])
            expected = lower(expected_checker)

            owned_loader = _RecordingLoader()
            program = owned_loader.discover(path)
            self.assertIs(program, owned_loader._owned_program)
            actual = owned_loader._check_and_lower_owned_fresh()
            self.assertEqual(actual.dump(), expected.dump())
            with self.assertRaises(RuntimeError):
                owned_loader._check_and_lower_owned_fresh()
            with self.assertRaises(RuntimeError):
                owned_loader.check(program)
            with self.assertRaises(RuntimeError):
                owned_loader.discover(path)

    def test_owned_method_accepts_no_caller_supplied_checker(self):
        parameters = inspect.signature(_RecordingLoader._check_and_lower_owned_fresh).parameters
        self.assertEqual(tuple(parameters), ("self", "stable_bindings", "_function_reuse"))

    def test_owned_method_forwards_stable_bindings_and_reuse_transaction(self):
        source = "fn main()->i32 { return helper(7) }\nfn helper(x:i32)->i32 { return x+1 }"
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_source(directory, source)
            expected_loader = _RecordingLoader(stable_identities=True)
            _, checker, diagnostics, _ = expected_loader.load(path)
            self.assertEqual(diagnostics, [])
            expected = lower(checker, stable_bindings=True)

            loader = _RecordingLoader(stable_identities=True)
            loader.discover(path)
            transaction = _Transaction({}, False)
            actual = loader._check_and_lower_owned_fresh(
                stable_bindings=True, _function_reuse=transaction)
            self.assertEqual(actual.dump(), expected.dump())
            self.assertEqual(transaction.body_hits, 0)

    def test_owned_check_failure_is_reported_and_loader_is_consumed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_source(directory, "fn main()->i32 { return true }")
            loader = _RecordingLoader()
            loader.discover(path)
            with self.assertRaises(Fault) as caught:
                loader._check_and_lower_owned_fresh()
            self.assertEqual(caught.exception.diagnostic.code, "E103")
            with self.assertRaises(RuntimeError):
                loader._check_and_lower_owned_fresh()

    def test_missing_or_prechecked_program_attempt_consumes_loader(self):
        loader = _RecordingLoader()
        with self.assertRaises(RuntimeError):
            loader._check_and_lower_owned_fresh()
        with self.assertRaises(RuntimeError):
            loader.discover("unused.crk")

        with tempfile.TemporaryDirectory() as directory:
            path = self.write_source(directory, "fn main()->i32 { return 1 }")
            checked_loader = _RecordingLoader()
            program = checked_loader.discover(path)
            _, diagnostics = checked_loader.check(program)
            self.assertEqual(diagnostics, [])
            with self.assertRaises(RuntimeError):
                checked_loader._check_and_lower_owned_fresh()

    def test_capture_manifest_keeps_the_cloned_lowering_path(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_source(directory, "fn main()->i32 { return 1 }")
            with patch("crank_lang.incremental.semantic_dependencies._lower_owned_fresh",
                       side_effect=AssertionError("owned path used")):
                manifest = capture_manifest(path)
            self.assertEqual(manifest.entry_path, str(path.absolute()))


if __name__ == "__main__":
    unittest.main()
