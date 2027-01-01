"""Interpreter and synthetic process checks for the hosted service-scan comparison."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from program_runs import Interpreted
from tools.bench import simd_scan_app as app


class ServiceScanApplicationTests(unittest.TestCase):
    def test_isolated_projects_change_only_the_scanner(self):
        main = (app.log.APP / "main.crk").read_bytes()
        entry = (app.log.APP / "entry.crk").read_bytes()
        with tempfile.TemporaryDirectory() as work:
            projects = app.prepare(Path(work))
            self.assertEqual(tuple(projects), app.ARMS)
            for arm, source in projects.items():
                self.assertEqual(source.read_bytes(), main)
                scanner = source.with_name("scanner.crk")
                text = source.with_name("entry.crk").read_bytes()
                if arm == "word":
                    self.assertFalse(scanner.exists())
                    self.assertEqual(text, entry)
                else:
                    self.assertTrue(scanner.read_bytes().endswith(app.SOURCE.read_bytes()))
                    restored = text.replace(app.CALLS[arm].encode(), b"bytes.visible_ascii_end(line, from)")
                    self.assertEqual(restored.replace(b'import "project:scanner"', b'import "core:bytes"'), entry)
                    with self.assertRaises(ValueError):
                        app.entry_for(text, arm)

    def test_interpreter_runs_the_application_and_preserves_output(self):
        prefix = b"2026-12-12T13:37:00Z ERROR "
        wire = prefix + b"~" * 64 + b" 72 ok\n" + prefix + b"A" * 63 + b"\x80 4 invalid"
        expected = app.log.programs.log_case("two", wire).stdout
        with tempfile.TemporaryDirectory() as work:
            for arm, source in app.prepare(Path(work)).items():
                with self.subTest(arm=arm):
                    status, output, error = Interpreted(source, 2_000_000).run(given=wire)
                    self.assertEqual((status, output, error), (0, expected, b""))

    def test_every_exit_and_exact_stdout_are_checked(self):
        usage = SimpleNamespace(ru_utime=0.001, ru_stime=0.0005, ru_maxrss=123)
        current = None

        def start(command, **kwargs):
            status, out, err = current
            kwargs["stdout"].write(out)
            kwargs["stderr"].write(err)
            return contextlib.nullcontext(SimpleNamespace(returncode=status))

        with tempfile.TemporaryDirectory() as work, patch.object(app.subprocess, "Popen", side_effect=start), \
                patch.object(app, "wait_usage", return_value=usage):
            stdin = Path(work) / "stdin"
            stdin.write_bytes(b"input")
            current = (0, b"summary", b"")
            with patch.object(app.time, "perf_counter_ns", side_effect=[0, 3_000_000]):
                self.assertEqual(app.execute("candidate", stdin, b"summary"),
                                 {"cpu_ns": 1_500_000, "wall_ns": 3_000_000})
            for current in ((1, b"summary", b""), (0, b"summary", b"warning"),
                            (0, b"summary!", b""), (0, b"short", b"")):
                with self.assertRaisesRegex(ValueError, "unexpected exit"):
                    app.execute("candidate", stdin, b"summary")

    def test_rss_checks_output_in_separate_runs_including_zero_readings(self):
        target = Path("input.log")
        for code, out, err in ((0, b"expected", b""), (1, b"expected", b""), (0, b"", b""), (0, b"expected", b"warn")):
            result = SimpleNamespace(returncode=code, stdout=out, stderr=err, peak_rss_kib=0)
            with patch.object(app.benchmark_rss, "run_with_peak_rss", return_value=result) as collect:
                if code or out != b"expected" or err:
                    with self.assertRaisesRegex(ValueError, "RSS probe"):
                        app.peak_rss("candidate", target, b"expected")
                else:
                    self.assertEqual(app.peak_rss("candidate", target, b"expected"), 0)
                collect.assert_called_once_with(["candidate"], input_path=target, timeout=60)

    def test_per_child_wait_and_timeout(self):
        child = SimpleNamespace(pid=27)
        with patch.object(app.os, "pidfd_open", return_value=42, create=True), \
                patch.object(app.os, "close") as close, patch.object(app.select, "select", return_value=([42], [], [])), \
                patch.object(app.os, "wait4", return_value=(27, 0, "usage"), create=True) as wait:
            self.assertEqual(app.wait_usage(child), "usage")
            wait.assert_called_once_with(27, 0)
            self.assertEqual(child.returncode, 0)
            close.assert_called_once_with(42)
        with patch.object(app.os, "pidfd_open", return_value=42, create=True), \
                patch.object(app.os, "close") as close, patch.object(app.select, "select", return_value=([], [], [])), \
                patch.object(child, "kill", create=True) as kill, self.assertRaises(TimeoutError):
            app.wait_usage(child)
        kill.assert_called_once()
        close.assert_called_once_with(42)

    def test_host_gate(self):
        with patch.object(app.timing.tasks, "hosted", return_value=False), patch.object(app, "build") as build, \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            app.main(["--output", "ignored", "--summary", "ignored"])
        build.assert_not_called()

    def test_capture_rejects_replaced_binary(self):
        with tempfile.TemporaryDirectory() as work, patch.object(app.subprocess, "check_output") as dump:
            path = Path(work) / "program"
            path.write_bytes(b"replaced")
            builds = {"word": {"program_sha256": app.log.programs.digest(b"measured")}}
            with self.assertRaisesRegex(ValueError, "executable changed"):
                app.capture({"word": path}, builds, Path(work))
            dump.assert_not_called()

    def test_unrepresentative_cases_fail_before_timing(self):
        short = app.simd_scan_logs.PREFIX + b"api 1 ok"
        long = short + b"x" * 64
        for name, wire in (("mixed", long), ("extended", short), ("short", long), ("boundaries", short)):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as work, \
                    patch.object(app.simd_scan_logs, "cases", return_value={name: (wire, b"stdout")}), \
                    patch.object(app, "execute") as execute, self.assertRaisesRegex(ValueError, "coverage"):
                app.measure(dict.fromkeys(app.ARMS, "mock"), Path(work), True)
            execute.assert_not_called()

    def test_paired_application_report_and_same_binary_controls(self):
        inputs = {name: (name.encode(), b"stdout") for name in (*app.TIMED, "malformed", "empty")}
        short = app.simd_scan_logs.PREFIX + b"api 1 ok"
        long = short + b"x" * 64
        inputs["mixed"] = (short + b"\n" + long, b"stdout")
        inputs["extended"] = inputs["boundaries"] = (long, b"stdout")
        host = {"architecture": "mock", "cpu_model": "test", "revision": "head"}
        runs = []

        def build(command, **kwargs):
            output = command[-1]
            self.assertEqual(tuple(command[4:-2]), app.log.FLAGS)
            self.assertEqual(kwargs["cwd"], output.parent)
            output.mkdir()
            arm = output.parent.name
            (output / "program").write_bytes(b"same" if arm in ("logical64", "grouped256") else arm.encode())

        def execute(path, stdin, expected):
            arm = path.parent.parent.name
            runs.append((arm, stdin.stem))
            self.assertEqual((stdin.read_bytes(), expected), inputs[stdin.stem])
            return {"wall_ns": 1 if arm == "logical64" else 2, "cpu_ns": 1}

        for smoke, passes in ((True, 8), (False, 24)):
            runs.clear()
            with tempfile.TemporaryDirectory() as work, patch.object(app.timing.tasks, "hosted", return_value=True), \
                    patch.object(app.benchmark_rss, "prepare_collector", return_value={"method": "test"}), \
                    patch.object(app, "peak_rss", return_value=32) as rss, \
                    patch.object(app.subprocess, "check_output", return_value=b"assembly") as dump, \
                    patch.object(app.timing, "runner", return_value=host), patch.object(app.subprocess, "run", side_effect=build), \
                    patch.object(app.simd_scan_logs, "cases", return_value=inputs), patch.object(app, "execute", side_effect=execute):
                output, summary = Path(work) / "app", Path(work) / "summary.md"
                app.main(["--output", str(output), "--summary", str(summary)] + (["--smoke"] if smoke else []))
                data = json.loads((output / "log-summary.json").read_text())
                self.assertEqual("Smoke only" in summary.read_text(), smoke)
                self.assertIn("64-byte block available for 1 of 2 service scans", summary.read_text())
                self.assertEqual(data["inputs"]["mixed"]["eligibility"]["eligible_64"], 1)
                self.assertEqual(dump.call_count, len(app.ARMS))
                for arm in app.ARMS:
                    assembly = (output / f"{arm}.asm").read_bytes()
                    self.assertEqual(data["builds"][arm]["assembly_sha256"], app.log.programs.digest(assembly))
            self.assertEqual(data["rss_collector"], {"method": "test"})
            self.assertEqual(rss.call_count, len(app.TIMED) * 8 * (1 if smoke else 3))
            self.assertTrue(data["identical_wide_binaries"])
            self.assertEqual(len(data["orders"]), passes)
            self.assertEqual(set(data["cases"]), set(app.TIMED))
            self.assertEqual(runs, [(arm, name) for name in inputs for arm in app.ARMS] +
                             [("word" if arm.startswith("control") else arm, name)
                              for name in app.TIMED for order in data["orders"] for arm in order])
            for case in data["cases"].values():
                self.assertEqual(case["control"]["paired_speedup"], 1)
                self.assertEqual(case["metrics"]["word"]["peak_rss_kib"]["samples"], [32] * len(data["rss_orders"]))
                self.assertEqual(set(case["logical64_vs"]), set(app.ARMS) - {"logical64"})
                for comparison in case["logical64_vs"].values():
                    self.assertEqual(comparison, {"paired_speedup": 2, "wins": passes})
