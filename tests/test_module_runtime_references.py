"""A retained runtime scan must agree with fresh C emission, including split units."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend
from crank_lang.incremental import module_c, program_join
from crank_lang.incremental.module_store import ModuleStore
from crank_lang.support.compiler_profile import CompilerProfiler


SOURCE = "fn local(x: i32) -> i32 { return x + 3 }\nfn main() { print(local(2)) }\n"


class RuntimeReferenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.entry = Path(directory.name).resolve() / "main.crk"
        self.store = module_c.keep(ModuleStore(self.entry))

    @property
    def held(self):
        return self.store.keep_lowered.c

    def request(self, source=SOURCE, *, scans, runtime=None):
        self.entry.write_text(source)
        program_join.check_program(self.store)
        with patch.object(backend, "referenced_names", wraps=backend.referenced_names) as scanned:
            result = module_c.emit(self.store)
        self.assertIsNone(module_c.difference(result, module_c.clean(self.store)))
        if runtime is None:
            runtime = self.held.runtime
        self.assertTrue(runtime and result.native_header.startswith(runtime))
        self.assertEqual(sum(call.args[0] == runtime for call in scanned.call_args_list), scans)
        return result

    def test_body_and_runtime_edits_in_both_directions(self):
        original = self.request(scans=1)
        initial = self.held
        edited = self.request(SOURCE.replace("x + 3", "x + 4"), scans=0)
        self.assertNotEqual(original.source, edited.source)
        self.assertIsNone(module_c.difference(original, self.request(scans=0)))
        floating = SOURCE.replace("print(local(2))", "print(local(2), 1.5)")
        self.request(floating, scans=1)
        self.assertEqual(initial.named, self.held.named)
        self.assertNotEqual(initial.runtime, self.held.runtime)
        self.request(floating, scans=0)
        self.assertIsNone(module_c.difference(original, self.request(scans=1)))

    def test_symbol_change_invalidates_identical_runtime(self):
        original = self.request(scans=1)
        initial = self.held
        self.request(SOURCE + "fn extra() -> i32 { return 1 }\n", scans=1)
        self.assertEqual(initial.runtime, self.held.runtime)
        self.assertNotEqual(initial.named, self.held.named)
        self.assertIsNone(module_c.difference(original, self.request(scans=1)))
        # A map with the same set of C spellings can point at different IR names.
        self.held.named[next(iter(self.held.named))] = "different"
        self.request(scans=1)

    def test_same_entry_in_two_stores_has_independent_scans(self):
        original = self.request(scans=1)
        first = self.store
        self.store = module_c.keep(ModuleStore(self.entry))
        with CompilerProfiler() as cold:
            self.request(scans=1)
        self.assertEqual(cold.counters["runtime scan hits"], 0)
        self.request(SOURCE.replace("print(local(2))", "print(local(2), 1.5)"), scans=1)
        self.store = first
        with CompilerProfiler() as warm:
            self.assertIsNone(module_c.difference(original, self.request(scans=0)))
        self.assertEqual(warm.counters["runtime scan hits"], 1)
        self.assertEqual(warm.counters["runtime scan chars avoided"], len(self.held.runtime))
        self.assertEqual(warm.counters["runtime scan bytes kept"], self.held.runtime_bytes)

    def test_failed_verification_preserves_last_successful_scan(self):
        original = self.request(scans=1)
        initial = self.held
        self.entry.write_text(SOURCE.replace("print(local(2))", "print(local(2), 1.5)"))
        program_join.check_program(self.store)
        with patch.object(module_c, "verify", side_effect=RuntimeError("reject emission")):
            with self.assertRaisesRegex(RuntimeError, "reject emission"):
                module_c.emit(self.store, verified=True)
        self.assertIs(self.held, initial)
        self.assertIsNone(module_c.difference(original, self.request(scans=0)))

    def test_budget_charges_the_runtime_and_nonempty_result(self):
        self.request(scans=1)
        symbol = next(key for key, name in self.held.named.items() if name == "local")
        include = backend.include_float_formatter

        # Only one character of the runtime changes. Its length and the
        # complete symbol map stay fixed while its linkage needs change.
        marker = symbol + "x"

        def marked(header, floats):
            return include(header, floats) + f"\n/* {marker} */"

        with patch.object(backend, "include_float_formatter", marked):
            self.request(scans=1)
            self.assertNotIn("local", self.held.runtime_names)
            marker = symbol + " "
            self.request(scans=1)
            runtime = self.held.runtime
            names = frozenset(backend.referenced_names(runtime, self.held.named))
            self.assertIn("local", names)
            size = sys.getsizeof(runtime) + sys.getsizeof(names) + sum(map(sys.getsizeof, names))
            with patch.object(module_c, "RUNTIME_BYTES", size):
                self.request(scans=0)
                self.assertEqual(self.held.runtime, runtime)
                self.assertEqual(self.held.runtime_bytes, size)
                self.assertEqual(self.held.runtime_names, names)
            with patch.object(module_c, "RUNTIME_BYTES", size - 1):
                self.request(scans=0, runtime=runtime)
                self.assertIsNone(self.held.runtime)
                self.assertIsNone(self.held.runtime_names)
                self.assertEqual(self.held.runtime_bytes, 0)
                self.request(scans=1, runtime=runtime)
                self.assertIsNone(self.held.runtime)
