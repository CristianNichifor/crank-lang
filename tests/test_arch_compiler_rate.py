"""tools/bench/benchmark_compiler_rate.py: counts, limits and a tiny real measurement."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tools.bench import benchmark_compiler_rate as rate
from tools.bench import benchmark_scalability as scaling

ROOT = Path(__file__).resolve().parents[1]


class SourceCountTests(unittest.TestCase):
    def test_counts_come_from_the_files_once_each(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "a.crk").write_text("// note\nfn main() {\n\n    print(1 + 2)\n}\n")
            (root / "b.crk").write_text("// note\nfn other() -> i32 { return 3 }")  # no final newline
            counts = rate.source_metrics([root / "a.crk", root / "b.crk", root / "." / "a.crk"])
            self.assertEqual(counts["files"], 2)
            self.assertEqual(counts["physical_lines"], 7)
            self.assertEqual(counts["unique_physical_lines"], 6)  # "// note" is in both files
            self.assertEqual(counts["blank_lines"], 1)
            self.assertEqual(counts["comment_only_lines"], 2)
            self.assertEqual(counts["bytes"], sum(p.stat().st_size for p in root.glob("*.crk")))
            # fn main ( ) { print ( 1 + 2 ) } and fn other ( ) -> i32 { return 3 }
            self.assertEqual(counts["tokens"], 12 + 10)
            self.assertEqual(counts["bundled_files"], 0)
            self.assertEqual(counts, rate.source_metrics([root / "b.crk", root / "a.crk"]))
            self.assertIsNone(rate.source_metrics([root / "a.crk"], tokens=False)["tokens"])

    def test_bundled_modules_are_counted_apart(self):
        bundled = sorted((ROOT / "core").rglob("*.crk"))[0]
        counts = rate.source_metrics([bundled], tokens=False)
        self.assertEqual(counts["bundled_files"], 1)
        self.assertEqual(counts["bundled_physical_lines"], counts["physical_lines"])

    def test_dependency_file_sources(self):
        text = "out/module.c out/module.h: \\\n  /src/main.crk \\\n  /src/with\\ space.crk\n\n/src/main.crk:\n"
        self.assertEqual(rate.depfile_sources(text), ["/src/main.crk", "/src/with space.crk"])
        with self.assertRaisesRegex(rate.RateError, "no rule"):
            rate.depfile_sources("nothing here\n")


class LimitTests(unittest.TestCase):
    def test_darwin_virtual_mapping_base(self):
        with patch.object(rate.sys, "platform", "darwin"), patch.object(rate.subprocess, "check_output") as ps:
            ps.return_value = "   410000000\n"
            self.assertEqual(rate.default_address_space_base(), 410000000 * 1024)
            ps.return_value = ""
            with self.assertRaisesRegex(rate.RateError, "virtual size"):
                rate.default_address_space_base()

    def test_sizes_offered(self):
        self.assertEqual(rate.SIZES, {"10k": 10_000, "50k": 50_000, "100k": 100_000,
                                      "500k": 500_000, "1m": 1_000_000})

    def test_large_sizes_need_explicit_permission_before_any_work(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(rate, "measure_process", side_effect=AssertionError("ran a process")), \
                patch.object(scaling, "generate_workload", side_effect=AssertionError("generated")):
            for chosen in ({"sizes": ["50k"]}, {"sizes": ["10k", "1m"]}, {"lines": 10_001}):
                with self.assertRaisesRegex(rate.RateError, "--allow-large"):
                    rate.measure(Path(temp) / "out", **chosen)
            self.assertFalse((Path(temp) / "out").exists())
            errors = io.StringIO()
            with redirect_stderr(errors), self.assertRaises(SystemExit) as stopped:
                rate.main(["--size", "500k", "--output", str(Path(temp) / "out")])
            self.assertEqual(stopped.exception.code, 2)
            self.assertIn("--allow-large", errors.getvalue())

    def test_rejected_settings(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(rate, "measure_process", side_effect=AssertionError("ran a process")):
            out = Path(temp) / "out"
            with self.assertRaisesRegex(rate.RateError, "select"):
                rate.measure(out)
            with self.assertRaisesRegex(rate.RateError, "positive"):
                rate.measure(out, lines=40, samples=0)
            with self.assertRaisesRegex(rate.RateError, "positive"):
                rate.measure(out, lines=40, jobs=0)
            with patch.dict(rate.os.environ, {"UNI_COMPILER_PROFILE": "x.json"}):
                with self.assertRaisesRegex(rate.RateError, "UNI_COMPILER_PROFILE"):
                    rate.measure(out, lines=40)
            with self.assertRaisesRegex(rate.RateError, "not a .crk entry"):
                rate.measure(out, projects=[Path(temp) / "absent.crk"])
            out.mkdir()
            (out / "old.json").write_text("{}")
            with self.assertRaisesRegex(rate.RateError, "new or empty"):
                rate.measure(out, lines=40)
            self.assertEqual((out / "old.json").read_text(), "{}")

    def test_launch_artifact_omits_environment(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / "sample"
            settings = {"env": {"PRIVATE": "never-publish"}, "timeout_seconds": 1,
                        "address_space_bytes": 1000000, "cpu": None}
            with patch.object(rate.subprocess, "run", side_effect=RuntimeError("stop")) as launch:
                with self.assertRaisesRegex(RuntimeError, "stop"):
                    rate.measure_process(["example"], folder, settings)
            self.assertEqual(launch.call_args.kwargs["env"], settings["env"])
            self.assertNotIn("never-publish", (folder / "launch.json").read_text())

    @unittest.skipUnless(rate.os.name == "posix", "uses POSIX resource limits")
    def test_a_large_project_stops_before_its_samples(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "main.crk"
            source.write_text("fn main() {\n    print(1)\n}\n")
            with patch.object(rate, "LARGE_ABOVE", 2):
                report = rate.measure(Path(temp) / "out", projects=[source], samples=1, warmup=False)
            entry = report["workloads"][0]
            self.assertFalse(report["complete"])
            self.assertIn("--allow-large", entry["error"])
            self.assertEqual(entry["inputs"]["physical_lines"], 3)
            self.assertEqual(entry["phases"], {})


@unittest.skipUnless(rate.os.name == "posix", "uses POSIX resource limits")
class MeasurementTests(unittest.TestCase):
    """One real run: 60 generated lines and a three-line project, two fresh samples of each phase."""

    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        root = Path(cls.directory.name)
        cls.project = root / "project" / "main.crk"
        cls.project.parent.mkdir()
        cls.project.write_text("fn main() {\n    print(41 + 1)\n}\n")
        cls.output = root / "out"
        printed = io.StringIO()
        with redirect_stdout(printed):
            cls.status = rate.main(["--lines", "60", "--modules", "2", "--samples", "2", "--project",
                                    str(cls.project.parent), "--output", str(cls.output)])
        cls.printed = printed.getvalue()
        cls.report = json.loads((cls.output / "report.json").read_text())

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def test_report_is_complete_and_names_its_conditions(self):
        report = self.report
        self.assertEqual(self.status, 0)
        self.assertEqual(report["format"], rate.FORMAT)
        self.assertTrue(report["complete"])
        self.assertEqual([w["name"] for w in report["workloads"]], ["generated-60-lines", "project-0-main"])
        self.assertEqual(report["settings"]["native_jobs"], 1)
        self.assertEqual(report["settings"]["environment"]["UNI_NATIVE_JOBS"], "1")
        base = report["settings"]["address_space_base_bytes"]
        if sys.platform == "darwin":
            self.assertGreater(base, 0)
        else:
            self.assertEqual(base, 0)
        self.assertEqual(report["settings"]["address_space_bytes"], base + 8192 * 1024 * 1024)
        self.assertGreater(report["settings"]["timeout_seconds"], 0)
        for key in ("platform", "machine", "cpu_model", "logical_cpus", "memory_total_kib", "load_average_at_start"):
            self.assertIn(key, report["hardware"])
        for key in ("compiler_process", "output_folder", "native_objects_reused", "python_bytecode_before",
                    "python_bytecode_after"):
            self.assertIn(key, report["cache"])
        self.assertGreater(report["cache"]["python_bytecode_before"]["compiler_sources"], 0)
        self.assertEqual(set(report["warmup"]), set(rate.PHASES))
        self.assertIn("generated-60-lines emit 4 ", self.printed)
        self.assertIn("generated-60-lines native 4 ", self.printed)

    def test_inputs_are_the_files_the_compiler_read(self):
        generated, project = self.report["workloads"]
        files = sorted((self.output / "generated-60-lines" / "source" / "bench").glob("*.crk"))
        self.assertEqual(generated["inputs"], rate.source_metrics(files))
        self.assertEqual(generated["inputs"]["files"], 4)
        self.assertEqual(generated["inputs"]["physical_lines"],
                         sum(path.read_text().count("\n") for path in files))
        self.assertLess(generated["inputs"]["unique_physical_lines"], generated["inputs"]["physical_lines"])
        self.assertGreater(generated["inputs"]["tokens"], generated["inputs"]["physical_lines"])
        self.assertEqual(project["inputs"]["files"], 1)
        self.assertEqual(project["inputs"]["physical_lines"], 3)
        self.assertEqual(project["inputs"]["tokens"], 12)  # fn main ( ) { print ( 41 + 1 ) }
        self.assertEqual(project["source"], str(self.project.resolve()))
        self.assertEqual(self.project.read_text(), "fn main() {\n    print(41 + 1)\n}\n")
        self.assertEqual(sorted(p.name for p in self.project.parent.iterdir()), ["main.crk"])

    def test_phases_are_measured_apart_from_fresh_processes(self):
        for workload in self.report["workloads"]:
            self.assertEqual(tuple(workload["phases"]), rate.PHASES)
            emit, native = workload["phases"]["emit"], workload["phases"]["native"]
            for phase, record in workload["phases"].items():
                self.assertEqual(len(record["samples"]), 2)
                folders = set()
                for sample in record["samples"]:
                    self.assertEqual(sample["status"], 0)
                    self.assertFalse(sample["timed_out"])
                    self.assertGreater(sample["elapsed_ns"], 0)
                    self.assertGreater(sample["peak_rss_kib"], sample["launcher_floor_kib"])
                    self.assertGreater(sample["user_seconds"] + sample["system_seconds"], 0)
                    folders.add(sample["command"][-1])
                    self.assertFalse(Path(sample["command"][-1]).exists())  # removed after validation
                self.assertEqual(len(folders), 2)
                summary = record["summary"]
                self.assertEqual(summary["samples"], 2)
                self.assertFalse(summary["peak_rss_at_launcher_floor"])
                self.assertAlmostEqual(summary["physical_lines_per_second_median"],
                                       workload["inputs"]["physical_lines"] / summary["median_seconds"])
                self.assertAlmostEqual(summary["tokens_per_second_best"],
                                       workload["inputs"]["tokens"] / summary["min_seconds"])
            self.assertIn("--emit", emit["samples"][0]["command"])
            self.assertNotIn("--emit", native["samples"][0]["command"])
            # The C compiler ran in one phase only, in its own processes.
            self.assertGreater(native["summary"]["peak_rss_kib"], 0)
            self.assertNotIn("artifacts", emit["samples"][0]["output"])

    def test_outputs_are_validated(self):
        generated, project = self.report["workloads"]
        for workload in (generated, project):
            emitted = [sample["output"] for sample in workload["phases"]["emit"]["samples"]]
            self.assertEqual(emitted[0]["module.c"], emitted[1]["module.c"])
            self.assertGreater(emitted[0]["module.c"]["bytes"], 0)
            built = [sample["output"] for sample in workload["phases"]["native"]["samples"]]
            for output in built:
                self.assertEqual(output["native_units_reused"], 0)
                self.assertGreater(output["native_units"], 0)
            self.assertEqual(built[0]["artifacts"]["module.c"], built[1]["artifacts"]["module.c"])
        for sample in generated["phases"]["native"]["samples"]:
            self.assertTrue(sample["output"]["execution"]["ran"])
            self.assertTrue(sample["output"]["execution"]["matches_expected"])
        self.assertFalse(project["phases"]["native"]["samples"][0]["output"]["execution"]["ran"])

    def test_wrong_program_output_is_not_reported_as_a_rate(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(scaling, "expected_output", return_value="not the sum\n"):
            report = rate.measure(Path(temp) / "out", lines=40, modules=2, samples=1, phases=("native",),
                                  warmup=False)
        entry = report["workloads"][0]
        self.assertFalse(report["complete"])
        self.assertIn("differs from the independent result", entry["error"])
        self.assertNotIn("summary", entry["phases"]["native"])
        self.assertIn("INVALID", rate.table(report))

    def test_limits_stop_a_process_and_the_failure_is_kept(self):
        with tempfile.TemporaryDirectory() as temp:
            report = rate.measure(Path(temp) / "slow", lines=40, modules=2, samples=1, phases=("emit",),
                                  warmup=False, timeout=0.05)
            entry = report["workloads"][0]
            self.assertFalse(report["complete"])
            self.assertIn("timed out", entry["error"])
            self.assertTrue(entry["phases"]["emit"].get("error"))
            self.assertNotIn("summary", entry["phases"]["emit"])
            # The compiler's own memory footprint varies by Python and machine.
            # Exercise the actual child limit with a deterministic oversized request.
            probe = [sys.executable, "-I", "-S", "-c",
                     "import resource; assert resource.getrlimit(resource.RLIMIT_AS) == (256 << 20,)*2; "
                     "bytearray(300 << 20)"]
            limit = 256
            expected = "MemoryError"
            if sys.platform == "darwin":
                # A 256 MiB total would reject the launcher itself. Check an
                # explicit absolute cap, then request a mapping larger than it.
                limit = (rate.default_address_space_base() >> 20) + 256
                probe[-1] = ("import mmap, resource; "
                             f"assert resource.getrlimit(resource.RLIMIT_AS) == ({limit} << 20,)*2; "
                             f"mmap.mmap(-1, {limit + 1} << 20)")
                expected = "OSError"
            with patch.object(rate, "phase_command", return_value=probe):
                report = rate.measure(Path(temp) / "small", lines=40, modules=2, samples=1, phases=("emit",),
                                      warmup=False, memory_limit_mib=limit)
            self.assertFalse(report["complete"])
            self.assertEqual(report["settings"]["address_space_bytes"], limit << 20)
            self.assertIn(expected, report["workloads"][0]["error"])
            self.assertEqual(json.loads((Path(temp) / "small" / "report.json").read_text()), report)


if __name__ == "__main__":
    unittest.main()
