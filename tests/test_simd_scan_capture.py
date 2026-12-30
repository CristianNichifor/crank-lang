"""Offline checks for Linux scan code capture. No native tools required."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import simd_scan_capture as code


class ScanCaptureTests(unittest.TestCase):
    def test_exact_library_and_export_boundaries(self):
        symbols = """0000000000001000 000000000000000c T scan_128
000000000000100c 0000000000000002 T scan_256
"""
        assembly = """
0000000000001000 <scan_128>:
    1000:   call   1010 <helper>
    1005:   callq  *%rax
    1007:   jmp    1010 <helper>
000000000000100c <scan_256>:
    100c:   call   *%rcx
    100e:   call   *%rax
"""
        with tempfile.TemporaryDirectory() as work:
            path, directory = Path(work) / "module.so", Path(work) / "out"
            path.write_bytes(b"fixture")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            with patch.object(code.subprocess, "check_output", side_effect=[symbols, assembly]) as tool:
                code.capture(path, directory, digest, ("scan_128", "scan_256"))
            self.assertEqual([call.args[0][-1] for call in tool.call_args_list], [path, path])
            self.assertEqual((directory / "module.asm").read_text(encoding="utf-8"), assembly)
            report = json.loads((directory / "exports.json").read_text(encoding="utf-8"))
            self.assertEqual(report["module_sha256"], digest)
            self.assertEqual(report["exports"]["scan_128"], {
                "address": "0x1000", "symbol_bytes": 12,
                "static_call_sites": ["1000:   call   1010 <helper>", "1005:   callq  *%rax"]})
            self.assertEqual(report["exports"]["scan_256"]["static_call_sites"], ["100c:   call   *%rcx"])

    def test_arm_calls_and_aliased_labels(self):
        symbols = "20 10 T scan_word\n20 10 T scan_alias"
        assembly = """0000000000000020 <scan_alias>:
  20:   bl  40 <helper>
  24:   blr x16
  28:   b   30 <other>
  2c:   ret
  30:   bl  40 <helper>
"""
        rows = code.export_sites(symbols, assembly, ("scan_word", "scan_alias"))
        self.assertEqual(rows["scan_word"], rows["scan_alias"])
        self.assertEqual(rows["scan_word"]["static_call_sites"], ["20:   bl  40 <helper>", "24:   blr x16"])

    def test_missing_symbol_or_body_fails(self):
        for symbols in ("", "20 10 D scan", "20 0 T scan", "30 10 T scan"):
            with self.subTest(symbols=symbols), self.assertRaisesRegex(ValueError, "scan"):
                code.export_sites(symbols, "20: ret", ("scan",))

    def test_stale_module_fails_before_capture(self):
        with patch.object(code.subprocess, "check_output") as tool, tempfile.TemporaryDirectory() as work:
            path = Path(work) / "module.so"
            path.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "measured module"):
                code.capture(path, Path(work), hashlib.sha256(b"fixture").hexdigest(), ("scan",))
            tool.assert_not_called()

    def test_hosted_artifacts(self):
        workflow = Path(__file__).resolve().parents[1] / ".github/workflows/simd-scan.yml"
        text = workflow.read_text(encoding="utf-8")
        self.assertIn("--capture-dir simd-scan-code", text)
        self.assertIn("path: simd-scan-code/", text)
        self.assertIn("tools/bench/simd_scan_capture.py", text)
