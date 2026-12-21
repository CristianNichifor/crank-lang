"""Cross-link checks must reject successful commands that produce the wrong image."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.checks import native_cross


MACHO = """Arch: aarch64
AddressSize: 64bit
MachHeader {
  FileType: Executable (0x2)
}
"""
PE = """Arch: x86_64
AddressSize: 64bit
  IMAGE_FILE_EXECUTABLE_IMAGE (0x2)
  Magic: 0x20B
  Subsystem: IMAGE_SUBSYSTEM_WINDOWS_CUI (0x3)
  Magic: MZ
"""


class NativeCrossTests(unittest.TestCase):
    def test_requires_matching_architecture_and_executable_kind(self):
        for target, sample, wrong_cpu, other, invalid in (
            ("aarch64-macos", MACHO, "x86_64-macos", "aarch64-windows-gnu",
             MACHO.replace("Executable (0x2)", "DynamicLibrary (0x6)")),
            ("x86_64-windows-gnu", PE, "aarch64-windows-gnu", "x86_64-macos",
             PE + "    IMAGE_FILE_DLL (0x2000)\n"),
        ):
            native_cross.verify_header(target, sample)
            for name, header in ((wrong_cpu, sample), (other, sample), (target, invalid),
                                 (target, sample.replace("64bit", "32bit")), (target, "")):
                with self.subTest(target=name, header=header), self.assertRaises(ValueError):
                    native_cross.verify_header(name, header)

    def test_missing_toolchain_fails_before_building(self):
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run([sys.executable, native_cross.__file__], cwd=folder,
                                    env={**os.environ, "PATH": folder}, capture_output=True,
                                    text=True, timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertIn("missing required tools", result.stderr)
        self.assertIn("zig", result.stderr)
        self.assertIn("llvm-readobj", result.stderr)

    def test_checks_every_link_output_and_propagates_failures(self):
        linked, inspected = [], []

        def run(command, *, check, **kwargs):
            self.assertTrue(check)
            if command[0] == sys.executable:
                command[-1].mkdir()
            elif command[0] == "zig":
                target = command[command.index("-target") + 1]
                binary = command[-1]
                linked.append((binary.parent.name, target))
                binary.write_text(target)
            else:
                self.assertEqual(command[:2], ["llvm-readobj", "--file-headers"])
                binary = command[-1]
                target = binary.read_text()
                inspected.append((binary.parent.name, target))
                cpu = target.split("-")[0]
                header = (MACHO if "macos" in target else PE).replace("aarch64", cpu).replace("x86_64", cpu)
                return subprocess.CompletedProcess(command, 0, stdout=header)

        with tempfile.TemporaryDirectory(prefix="cross build ") as folder, patch("builtins.print"):
            with patch.object(subprocess, "run", side_effect=run):
                native_cross.cross_link(Path(folder))
            with patch.object(subprocess, "run", side_effect=subprocess.CalledProcessError(1, "crank")):
                with self.assertRaises(subprocess.CalledProcessError):
                    native_cross.cross_link(Path(folder))
        self.assertCountEqual(linked, [(name, cpu + "-" + os_name)
                                       for name in ("borrowed-lookup", "buffers")
                                       for cpu in ("aarch64", "x86_64")
                                       for os_name in ("macos", "windows-gnu")])
        self.assertEqual(linked, inspected)
