"""Host tool discovery without invoking the compiler or relying on installed tools."""
import io
import os
from pathlib import Path
import platform
import subprocess
import sys
import unittest
from unittest.mock import patch

from crank_lang.backends.c import native_build
from crank_lang.tooling import env_tools


class EnvToolTests(unittest.TestCase):
    def test_missing_tools_keep_the_running_interpreter_and_backend_requirements(self):
        for target, linker in ((native_build.ELF, "ld"), (native_build.MACHO, "ld"),
                               (native_build.COFF, "lld-link")):
            with (self.subTest(target=target), patch.object(native_build, "host_target", return_value=target),
                  patch.object(env_tools.version_info, "report", return_value={"revision": "test"}) as version,
                  patch.object(env_tools.shutil, "which", return_value=None),
                  patch.object(subprocess, "Popen") as start):
                report = env_tools.tool_report(Path("root"))
                start.assert_not_called()
                version.assert_called_once_with(Path("root"))
                self.assertEqual(report["toolchain"], {"revision": "test"})
                tools = report["tools"]
                self.assertEqual(set(tools), {"python", "clang", linker, "wasm-ld", "node"})
                self.assertEqual(tools["python"], {"path": str(Path(sys.executable).absolute()),
                                                   "version": platform.python_version()})
                for name in tools.keys() - {"python"}:
                    self.assertEqual(tools[name], {"path": None, "version": None})
                self.assertEqual(report["backends"], {
                    "interpreter": {"tools": ["python"], "run_tools": []},
                    "native": {"tools": ["python", "clang", linker], "run_tools": []},
                    "wasm": {"tools": ["python", "clang", "wasm-ld"], "run_tools": ["node"]},
                    "direct-wasm": {"tools": ["python"], "run_tools": ["node"]},
                })

    def test_absolute_alias_and_bounded_version_line(self):
        alias = Path("tools with spaces") / "wasm-ld"
        with (patch.object(env_tools.shutil, "which", return_value=str(alias)),
              patch.object(env_tools, "_banner_ready", return_value=True),
              patch.object(subprocess, "Popen") as start):
            process = start.return_value.__enter__.return_value
            process.wait.return_value = 0
            process.stdout = io.BytesIO(b"\nLLD 20\r\nmore\n")
            result = env_tools._tool("wasm-ld")
            self.assertEqual(result, {"path": str(alias.absolute()), "version": "LLD 20"})
            start.assert_called_once_with([str(alias.absolute()), "--version"], stdin=subprocess.DEVNULL,
                                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            process.wait.assert_called_once_with(timeout=1)
            process.stdout = io.BytesIO(b"a" * 8000)
            self.assertEqual(env_tools._version(str(alias)), "a" * 256)
            self.assertEqual(process.stdout.tell(), 4096)

    def test_inherited_pipe_never_waits_for_a_descendant(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, writer)
        with os.fdopen(reader, "rb") as stream, patch.object(subprocess, "Popen") as start:
            process = start.return_value.__enter__.return_value
            process.wait.return_value = 0
            process.stdout = stream
            # Keep the writer open, as a child of a version wrapper might.
            # An accidental blocking read must fail the test immediately.
            with patch.object(stream, "read1", side_effect=AssertionError("empty pipe")):
                self.assertIsNone(env_tools._version("clang"))
            os.write(writer, b"clang wrapper 21\n")
            self.assertEqual(env_tools._version("clang"), "clang wrapper 21")

    def test_version_failure_preserves_discovered_path(self):
        path = str(Path("node").absolute())
        with (patch.object(env_tools.shutil, "which", return_value=path),
              patch.object(subprocess, "Popen") as start):
            expected = {"path": path, "version": None}
            process = start.return_value.__enter__.return_value
            process.wait.return_value = 1
            self.assertEqual(env_tools._tool("node"), expected)
            process.wait.side_effect = subprocess.TimeoutExpired(path, 1)
            self.assertEqual(env_tools._tool("node"), expected)
            process.kill.assert_called_once_with()
            start.side_effect = OSError("no longer installed")
            self.assertEqual(env_tools._tool("node"), expected)
