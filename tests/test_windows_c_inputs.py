"""Portable checks of the SDK import library used by both SQLite applications."""

from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c import native_build
from crank_lang.frontend.c_inputs import File, Library, read_inputs
from crank_lang.frontend.frontend import Fault

SQLITE = Path(__file__).resolve().parents[1] / "libraries/sqlite"
HEADERS = b"    Machine      : 8664 (x64)\r\n    DLL name     : WinSQLite3.dll\r\n"


class WindowsInputs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        sdk = Path(temp.name) / "Windows Kits"
        self.lib = sdk / "Lib/10.0.26100.0/um/x64/winsqlite3.lib"
        self.lib.parent.mkdir(parents=True)
        self.lib.write_bytes(b"fixture")
        self.enterContext(patch.dict(os.environ, {"WindowsSdkDir": str(sdk), "WindowsSDKVersion": "10.0.26100.0\\"}))
        self.enterContext(patch.object(native_build, "host_target", return_value=native_build.COFF))
        self.which = self.enterContext(patch.object(native_build.shutil, "which", return_value="dumpbin.exe"))
        self.tool = self.enterContext(patch.object(native_build, "run"))
        self.tool.return_value.stdout = HEADERS
        self.sqlite = Library("sqlite", str(SQLITE), read_inputs(SQLITE), None)

    def alternative(self, **changes):
        item, = self.sqlite.inputs.systems
        inputs = replace(self.sqlite.inputs, systems=(replace(item, **changes),))
        return replace(self.sqlite, name="second", inputs=inputs)

    def test_only_x64_sqlite_without_bundled_files(self):
        obj = File("lib/fixture.o", "x86_64-linux", "1.0", "MIT")
        mixed = replace(self.sqlite, inputs=replace(self.sqlite.inputs, files=(obj,)))
        with patch("sys.platform", "win32"), patch("platform.machine", return_value="AMD64") as cpu:
            self.assertEqual(native_build.c_input_target([self.sqlite]), "x86_64-windows")
            self.assertIsNone(native_build.c_input_target([self.sqlite, mixed]))
            self.assertIsNone(native_build.c_input_target([self.sqlite, self.alternative(name="other")]))
            cpu.return_value = "ARM64"
            self.assertIsNone(native_build.c_input_target([self.sqlite]))

    def test_record_selects_the_exact_import_library_once(self):
        other = self.alternative(soname=("winsqlite3.dll",))
        records = native_build.c_input_systems([self.sqlite, other], "clang")
        record, = records
        self.assertEqual(record["soname"], "winsqlite3.dll")
        self.assertEqual(record["sha256"], sha256(self.lib.read_bytes()).hexdigest())
        self.assertEqual([owner["library"] for owner in record["libraries"]], ["sqlite", "second"])
        self.assertEqual(native_build.COFF.library_options(records), [str(self.lib)])
        self.tool.assert_called_once()
        self.assertEqual(self.tool.call_args.args[0], ["dumpbin.exe", "/nologo", "/headers", str(self.lib.resolve())])
        self.assertEqual(self.tool.call_args.kwargs["env"]["VSLANG"], "1033")
        native_build.verify_foreign_inputs(records)
        self.lib.write_bytes(b"replacement")
        with self.assertRaisesRegex(ValueError, "changed during build"):
            native_build.verify_foreign_inputs(records)

    def rejected(self, *owners):
        with self.assertRaises(Fault) as caught:
            native_build.c_input_systems(owners or [self.sqlite], "clang")
        error = caught.exception.diagnostic
        self.assertEqual(error.code, "E824")
        self.assertIn("winsqlite3", error.message)

    def test_every_owner_must_declare_the_windows_dll(self):
        linux = self.alternative(soname=("libsqlite3.so.0",))
        self.rejected(linux)
        self.tool.assert_not_called()
        self.rejected(self.sqlite, linux)

    def test_missing_or_invalid_sdk_never_searches_other_libraries(self):
        for env in ({"WindowsSdkDir": "."}, {"WindowsSDKVersion": ""}, {"WindowsSDKVersion": "../latest"}):
            with patch.dict(os.environ, env):
                self.rejected()
        self.lib.unlink()
        self.rejected()
        self.tool.assert_not_called()

    def test_dumpbin_absent_or_failed(self):
        self.which.return_value = None
        self.rejected()
        self.which.return_value = "dumpbin.exe"
        self.tool.side_effect = subprocess.CalledProcessError(1, ["dumpbin.exe"])
        self.rejected()

    def test_empty_wrong_or_mixed_short_imports(self):
        arm = HEADERS.replace(b"8664", b"AA64")
        wrong = HEADERS.replace(b"WinSQLite3", b"sqlite3")
        for data in (b"", arm, wrong, HEADERS + arm, HEADERS + wrong):
            with self.subTest(data=data):
                self.tool.return_value.stdout = data
                self.rejected()
