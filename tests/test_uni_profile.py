import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from crank_lang.tooling import alloc_profile
from crank_lang.backends.c import backend
from crank_lang.backends.c.native_build import COFF, host_target
from crank_lang.frontend.modules import compile_path

PROGRAM = ROOT / "tests" / "fixtures" / "alloc-profile.crk"
ARENA = ROOT / "examples" / "arena-buffers.crk"


class AllocationProfileTests(unittest.TestCase):
    def test_interpreter_counts_are_exact(self):
        report, _ = alloc_profile.profile_interpreter(PROGRAM)
        self.assertTrue(report["consistent"])
        self.assertEqual(report["totals"], {"allocations": 2, "bytes_allocated": 58, "frees": 2, "reallocs": 1,
                                            "peak_live_bytes": 58, "live_allocations_at_exit": 0})
        self.assertEqual(report["domains"]["arena"]["allocations"], 0)
        sites = {(row["line"], row["function"], row["callee"]): row for row in report["sites"]}
        reserve = sites[(6, "main", "buffer.reserve")]
        self.assertEqual((reserve["allocations"], reserve["bytes_allocated"], reserve["reallocs"],
                          reserve["peak_live_bytes"]), (1, 48, 1, 48))
        fill = sites[(8, "main", "buffer.fill")]
        self.assertEqual((fill["allocations"], fill["bytes_allocated"], fill["frees"]), (1, 10, 1))
        self.assertTrue(all(row["file"].endswith("alloc-profile.crk") for row in report["sites"]))

    def test_native_agrees_with_interpreter(self):
        for program in (PROGRAM, ARENA):
            with self.subTest(program=program.name), tempfile.TemporaryDirectory() as scratch:
                expected, _ = alloc_profile.profile_interpreter(program)
                native = alloc_profile.profile_native(program, scratch)
                for name in alloc_profile.DOMAINS:
                    wanted, got = expected["domains"][name], native["domains"][name]
                    # The native runtime has no realloc: a growth is one allocation plus one free.
                    self.assertEqual(got["allocations"], wanted["allocations"] + wanted["reallocs"])
                    self.assertEqual(got["frees"], wanted["frees"] + wanted["reallocs"])
                self.assertEqual(native["totals"]["live_allocations_at_exit"], 0)
        native = alloc_profile.profile_native(PROGRAM, tempfile.mkdtemp())
        self.assertEqual((native["totals"]["bytes_allocated"], native["totals"]["peak_live_bytes"]), (58, 58))

    def test_hook_is_absent_without_the_flag(self):
        _, checker, diagnostics, _ = compile_path(PROGRAM)
        self.assertFalse(diagnostics)
        with tempfile.TemporaryDirectory() as plain, tempfile.TemporaryDirectory() as hooked:
            backend.build(checker, plain, target="native")
            alloc_profile.build_native(PROGRAM, hooked)
            self.assertFalse(backend.NATIVE_ALLOC_PROFILE)
            source = (Path(plain) / "module.c").read_bytes()
            # The emitted C is the same text; only the profiled command line defines the hook.
            self.assertEqual(source, (Path(hooked) / "module.c").read_bytes())
            def symbols(folder):
                # PE executables discard COFF symbols. Inspect their compiler inputs.
                if host_target() == COFF:
                    objects = sorted(Path(folder).rglob("*.o"))
                    self.assertTrue(objects)
                    command = ["llvm-nm", *objects]
                else:
                    command = ["nm", Path(folder) / host_target().program_name]
                return subprocess.run(command, check=True, capture_output=True, text=True).stdout

            self.assertNotIn("uni_alloc_profile", symbols(plain))
            self.assertIn("uni_alloc_profile", symbols(hooked))
            preprocess = lambda *flags: subprocess.run(
                ["clang", "-E", "-P", *flags, str(Path(plain) / "module.c")], check=True, capture_output=True).stdout
            self.assertNotIn(b"uni_alloc_profile", preprocess())
            self.assertIn(b"uni_alloc_profile", preprocess("-DUNI_ALLOC_PROFILE"))


class ProfileCommandTests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "crank"), "profile", *args], check=True,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout

    def test_alloc_json_schema(self):
        report = json.loads(self.run_cli("--alloc", "--json", str(PROGRAM)))
        self.assertEqual((report["schema"], report["version"], report["backend"]), ("uni.profile.alloc", 1, "interpreter"))
        self.assertEqual(set(report), {"schema", "version", "backend", "program", "totals", "domains", "sites", "consistent"})
        self.assertEqual(set(report["domains"]), {"system", "arena"})
        self.assertEqual(set(report["sites"][0]), {"file", "line", "function", "callee", "domain", "allocations",
                                                   "bytes_allocated", "frees", "reallocs", "peak_live_bytes"})
        self.assertIn("buffer.reserve", self.run_cli("--alloc", str(PROGRAM)))

    def test_functions_json_schema(self):
        report = json.loads(self.run_cli("--functions", "--json", str(PROGRAM)))
        self.assertEqual((report["schema"], report["version"], report["backend"]), ("uni.profile.functions", 1, "native"))
        self.assertTrue(report["counters"] is not None or report["unavailable"])
        if report["counters"] is not None: self.assertGreater(report["counters"]["instructions"], 0)

    def test_compiler_mode(self):
        report = json.loads(self.run_cli("--compiler", "--memory", "--json", str(PROGRAM)))
        self.assertEqual((report["schema"], report["version"]), ("uni.profile.compiler", 1))
        phases = {row["phase"]: row for row in report["phases"]}
        root = phases["compiler invocation"]
        self.assertGreater(root["inclusive_ns"], 0)
        self.assertGreaterEqual(root["inclusive_ns"], root["exclusive_ns"])
        self.assertGreater(root["peak_bytes"], 0)
        self.assertIn("exclusive ms", self.run_cli("--compiler", str(PROGRAM)))


if __name__ == "__main__":
    unittest.main()
