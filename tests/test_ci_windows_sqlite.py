"""Portable checks of the Windows capability report. No native tools run here."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import ci_windows_sqlite as probe

HEADERS = """    Version      : 0
    Machine      : 8664 (x64)
    DLL name     : winsqlite3.dll
    Symbol name  : sqlite3_step
"""
RESULTS = r"""dll_path=C:\Windows\System32\WinSQLite3.dll
version=3.45.0
sdk_version=3.29.0
sdk_nofollow=0
store=pass
index=pass
errors=pass
status=pass
"""


class WindowsSQLiteEvidence(unittest.TestCase):
    def test_selected_sdk_files_only(self):
        env = {"WindowsSdkDir": str(probe.ROOT), "WindowsSDKVersion": "10.0.26100.0\\"}
        header, library = probe.sdk_files(env)
        self.assertEqual(header, probe.ROOT / "Include/10.0.26100.0/um/winsqlite/winsqlite3.h")
        self.assertEqual(library, probe.ROOT / "Lib/10.0.26100.0/um/x64/winsqlite3.lib")
        for invalid in ({}, {"WindowsSdkDir": "."}, {"WindowsSDKVersion": "latest"}):
            with self.assertRaises(probe.Unavailable):
                probe.sdk_files({**env, **invalid} if invalid else {})

    def test_input_receipt_tracks_replacement_and_absence(self):
        with tempfile.TemporaryDirectory() as root:
            library = Path(root) / "winsqlite3.lib"
            with self.assertRaises(probe.Unavailable):
                probe.receipt(library)
            library.write_bytes(b"first")
            before = probe.receipt(library)
            library.write_bytes(b"other")
            self.assertNotEqual(probe.receipt(library)["sha256"], before["sha256"])
            self.assertEqual(before["resolved_path"], str(library.resolve()))

    def test_header_trace_excludes_other_sdks(self):
        path = r"C:\SDK Files\um\winsqlite\winsqlite3.h"
        trace = "Note: including file:    " + path + "\n"
        probe.check_header(trace, path.lower())
        for wrong in ("", trace.replace("SDK Files", "other"), trace + trace.replace("SDK Files", "other")):
            with self.assertRaises(ValueError):
                probe.check_header(wrong, path)

    def test_mixed_or_unknown_import_records_fail(self):
        probe.check_library(HEADERS)
        for text in ("", HEADERS.replace("8664", "AA64"), HEADERS.replace("winsqlite3", "sqlite3")):
            with self.assertRaises(ValueError):
                probe.check_library(text)
            if text:
                with self.assertRaises(ValueError):
                    probe.check_library(HEADERS + text)

    def test_required_abi_tracks_the_crank_declarations(self):
        required = probe.required_symbols(probe.WRAPPER.read_text(encoding="utf-8"))
        self.assertIn("sqlite3_next_stmt", required)
        self.assertIn("sqlite3_bind_blob", required)
        self.assertNotIn("memcpy", required)
        imports = "    WinSQLite3.dll\n" + "".join(f"    1B {name}\n" for name in required)
        probe.check_imports(imports, required)
        with self.assertRaisesRegex(ValueError, "sqlite3_bind_blob"):
            probe.check_imports(imports.replace("sqlite3_bind_blob", "sqlite3_bind_blob64"), required)
        with self.assertRaises(ValueError):
            probe.check_imports(imports.replace("WinSQLite3", "sqlite3"), required)

    def test_runtime_requires_every_stage_and_the_system_provider(self):
        def check(text):
            probe.check_results(probe.read_results(text), r"C:\Windows")
        check(RESULTS)
        for bad in (RESULTS + "status=pass\n", RESULTS.replace("System32", "Other"),
                    RESULTS.replace("index=pass", ""), RESULTS.replace("store=pass", "store=fail"),
                    RESULTS.replace("sdk_nofollow=0", ""), RESULTS.replace("errors=pass", "errors=fail")):
            with self.assertRaises(ValueError):
                check(bad)

    def test_probe_preserves_diagnostics_on_failure_or_missing_prerequisites(self):
        with tempfile.TemporaryDirectory() as root, redirect_stdout(io.StringIO()):
            out = Path(root)
            for problem, status in ((probe.Unavailable("no SDK"), "unavailable"),
                                    (ValueError("incomplete ABI"), "failed"), (None, "pass")):
                with patch.object(probe, "measure", side_effect=problem), patch.dict(os.environ, GITHUB_STEP_SUMMARY=""):
                    self.assertEqual(probe.probe(out), int(status != "pass"))
                report = json.loads((out / "report.json").read_text(encoding="utf-8"))
                self.assertEqual(report["status"], status)
                self.assertIn("Standalone C", report["limitations"])
                if problem:
                    self.assertEqual(report["reason"], str(problem))

    def test_native_selection_covers_both_applications_and_missing_provider(self):
        names = probe.application_tests()
        self.assertIn("tests.test_sqlite_store.SqliteStoreTests.test_busy_writer_and_busy_commit_leave_no_changes", names)
        self.assertIn("tests.test_doc_site_index.DocSiteIndexTests.test_busy_commit_rolls_back_refresh_and_allows_retry", names)
        self.assertIn("tests.test_doc_site_index.DocSiteIndexDependencyTests."
                      "test_missing_sqlite_stops_the_index_build_but_not_the_site", names)
        self.assertFalse(any("test_native_sanitizers" in name for name in names))
        self.assertEqual(len(names), len(set(names)))

    def test_application_failure_is_distinct_from_a_passing_sdk_probe(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, GITHUB_STEP_SUMMARY=""):
            out = Path(root)
            for passed in (True, False):
                with patch("scripts.ci_tool_tests.run", return_value=passed) as run:
                    self.assertEqual(probe.applications(out), int(not passed))
                    run.assert_called_once_with(probe.application_tests())
                report = json.loads((out / "applications.json").read_text(encoding="utf-8"))
                self.assertEqual(report["status"], "pass" if passed else "failed")
                self.assertEqual(report["selected"], probe.application_tests())
