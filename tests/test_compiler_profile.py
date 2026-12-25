import json
import os
import subprocess
import sys
import shutil
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from crank_lang.backends.c.native_build import host_target
from crank_lang.support.compiler_profile import CompilerProfiler
from crank_lang.frontend.frontend import compile_source


class CompilerProfileTests(unittest.TestCase):
    SOURCE = "fn main()->i32 { return 7 }"

    def test_is_absent_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "profile.json"
            compile_source(self.SOURCE)
            self.assertFalse(destination.exists())

    def test_records_nested_phases_without_changing_result(self):
        plain = compile_source(self.SOURCE)
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "profile.json"
            with CompilerProfiler(destination):
                profiled = compile_source(self.SOURCE)
            report = json.loads(destination.read_text())
        self.assertEqual(plain[-1], profiled[-1])
        phases = {event["phase"] for event in report["events"]}
        self.assertTrue({"parse", "checking"} <= phases)
        self.assertTrue(all(event["inclusive_ns"] >= event["exclusive_ns"] >= 0
                            for event in report["events"]))

    def test_records_parse_errors_and_preserves_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "profile.json"
            with CompilerProfiler(destination):
                _, _, _, diagnostics = compile_source("fn broken( {")
            report = json.loads(destination.read_text())
        self.assertTrue(diagnostics)
        self.assertIn("parse", {event["phase"] for event in report["events"]})

    def test_exact_nested_exclusive_time_and_independent_recorders(self):
        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "first.json"
            second = Path(directory) / "second.json"
            clock = iter((0, 10, 12, 20))
            with patch("crank_lang.support.compiler_profile.time.perf_counter_ns", side_effect=lambda: next(clock)):
                with CompilerProfiler(first) as outer:
                    with outer.scope("outer"):
                        with outer.scope("inner"):
                            pass
            with CompilerProfiler(second) as recorder:
                with recorder.scope("only"):
                    pass
            events = {event["phase"]: event for event in json.loads(first.read_text())["events"]}
            self.assertEqual(events["inner"]["inclusive_ns"], 2)
            self.assertEqual(events["outer"]["inclusive_ns"], 20)
            self.assertEqual(events["outer"]["exclusive_ns"], 18)
            self.assertIsNone(events["outer"]["parent_id"])

    def test_inert_profiler_does_not_read_clock(self):
        with patch("crank_lang.support.compiler_profile.time.perf_counter_ns", side_effect=AssertionError):
            compile_source(self.SOURCE)

    def test_existing_destination_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "existing.json"
            destination.write_text('{"status":"complete"}\n')
            with self.assertRaises(ValueError):
                CompilerProfiler(destination)

    def test_exception_and_nested_recorders_restore_active_state(self):
        from crank_lang.support.compiler_profile import active, phase
        with CompilerProfiler() as outer:
            with phase("outer"):
                with self.assertRaisesRegex(ValueError, "failure"):
                    with CompilerProfiler() as inner:
                        with phase("inner"):
                            raise ValueError("failure")
                self.assertIs(active(), outer)
            self.assertTrue(inner.events[0]["error"])
            self.assertEqual(inner.status, "error")
            self.assertIsNone(inner.events[0]["parent_id"])
        self.assertIsNone(active())

    def test_profiled_ir_c_and_direct_bytes_are_identical(self):
        from crank_lang.ir.ir import lower
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        def compile_all():
            _, _, checker, diagnostics = compile_source(self.SOURCE)
            self.assertEqual(diagnostics, [])
            ir = lower(checker)
            return ir.dump(), CBackend(ir).generate(), DirectWasmBackend(ir).generate()
        plain = compile_all()
        with CompilerProfiler():
            profiled = compile_all()
        self.assertEqual(plain, profiled)

    def cli(self, args, destination=None):
        environment = dict(os.environ)
        environment.pop("UNI_COMPILER_PROFILE", None)
        if destination is not None:
            environment["UNI_COMPILER_PROFILE"] = str(destination)
        return subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / "crank"), *map(str,args)],
                              capture_output=True, text=True, env=environment, timeout=60)

    def test_cli_failure_has_actual_status_and_no_output_change(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "bad.crk"
            source.write_text("fn broken( {")
            plain = self.cli(["check", source])
            profiled = self.cli(["check", source], root / "failure.json")
            self.assertEqual((plain.returncode,plain.stdout,plain.stderr),
                             (profiled.returncode,profiled.stdout,profiled.stderr))
            self.assertNotEqual(profiled.returncode, 0)
            report = json.loads((root / "failure.json").read_text())
            self.assertEqual(report["exit_code"], profiled.returncode)
            self.assertEqual(report["status"], "failed")
            again = self.cli(["check", source], root / "failure.json")
            self.assertNotEqual(again.returncode, 0)
            self.assertEqual(json.loads((root / "failure.json").read_text()), report)

    def test_import_has_no_environment_side_effect_or_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "absent.json"
            environment = dict(os.environ, UNI_COMPILER_PROFILE=str(destination))
            script = "import os,crank; assert os.environ.get('UNI_COMPILER_PROFILE')"
            process = subprocess.run([sys.executable, "-c", script], env=environment,
                                     cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)
            self.assertEqual(process.returncode,0,process.stderr)
            self.assertFalse(destination.exists())

    @unittest.skipUnless(shutil.which("clang"), "clang required")
    def test_native_cache_counters_and_cli_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "good.crk"
            source.write_text("fn main() { print(7) }")
            args = ["build", source, "--target", "native", "--native-artifact", "exe", "-o", root / "build"]
            first = self.cli(args, root / "first.json")
            self.assertEqual(first.returncode,0,first.stderr)
            second = self.cli(args, root / "second.json")
            self.assertEqual(second.returncode,0,second.stderr)
            one = json.loads((root/"first.json").read_text())
            two = json.loads((root/"second.json").read_text())
            self.assertEqual((one["status"],two["status"]),("complete","complete"))
            self.assertGreater(one["counters"]["native_objects_compiled"],0)
            self.assertEqual(two["counters"].get("native_objects_compiled",0),0)
            self.assertEqual(two["counters"]["native_objects_reused"],one["counters"]["native_objects_compiled"])
            phases = {event["phase"] for event in one["events"]}
            self.assertTrue({"native compilation","link","lower","specialization checking"} <= phases)
            self.assertEqual(subprocess.check_output([root / "build" / host_target().program_name],text=True),"7\n")


if __name__ == "__main__":
    unittest.main()
